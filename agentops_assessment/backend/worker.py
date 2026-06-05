from __future__ import annotations

import os
from typing import Any

from agentops_assessment.agent.executor import Executor
from agentops_assessment.agent.planner import Planner
from agentops_assessment.agent.tools import ToolRegistry
from agentops_assessment.backend import database
from agentops_assessment.redaction import redact

TERMINAL_STATES = {"running", "completed", "failed"}


def _fixtures_dir() -> str:
    return os.getenv("ASSESSMENT_FIXTURES_DIR", "fixtures")


def execute_run(run_id: str) -> None:
    """后台执行入口：Planner -> Executor 完整闭环。

    更新 running/completed/failed 状态，持久化每步事件，
    通过 ToolRegistry 调用工具，记录 token 成本与脱敏后的最终业务结果。
    幂等：重复触发同一 run 时不会重复执行。
    """
    with database.connect() as conn:
        database.init_db(conn)

        run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            return
        if run["status"] in TERMINAL_STATES:
            # 幂等守卫：避免重复触发导致重复执行。
            return

        task = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (run["task_id"],)
        ).fetchone()
        if task is None:
            _fail(conn, run_id, "关联任务不存在。")
            return

        requested_by = run["requested_by"]
        user = conn.execute(
            "SELECT permissions_json FROM users WHERE id = ?", (requested_by,)
        ).fetchone()
        user_permissions = database.decode_json(user["permissions_json"], []) if user else []

        conn.execute(
            "UPDATE runs SET status = ?, started_at = ? WHERE id = ?",
            ("running", database.now_iso(), run_id),
        )
        conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
            ("running", database.now_iso(), run["task_id"]),
        )
        conn.commit()

        planner = Planner()
        plan = planner.create_plan(task["prompt"], context={})

        if not plan.sku:
            _fail(conn, run_id, "未能从任务中识别 SKU，无法执行库存分析。")
            return

        def on_event(event_type: str, tool_name: str | None, payload: dict[str, Any]) -> None:
            database.insert_run_event(conn, run_id, event_type, redact(payload), tool_name)
            if event_type == "tool.call":
                database.insert_audit_log(
                    conn,
                    actor_id=requested_by,
                    action="tool.call",
                    resource=run_id,
                    payload=redact(
                        {"tool_name": tool_name, "status": payload.get("status")}
                    ),
                    decision="allow" if payload.get("status") == "success" else "deny",
                )
                if tool_name == "oa.create_approval_draft" and payload.get("status") == "success":
                    database.insert_audit_log(
                        conn,
                        actor_id=requested_by,
                        action="approval.draft.create",
                        resource=run_id,
                        payload=redact({"sku": plan.sku, "approval_type": "inventory_replenishment"}),
                        decision="allow",
                    )
            elif event_type == "tool.skipped" and tool_name == "oa.create_approval_draft":
                database.insert_audit_log(
                    conn,
                    actor_id=requested_by,
                    action="approval.draft.create",
                    resource=run_id,
                    payload=redact(
                        {
                            "sku": plan.sku,
                            "reason": payload.get("reason"),
                            "missing_permissions": payload.get("missing_permissions", []),
                        }
                    ),
                    decision="deny",
                )

        registry = ToolRegistry.with_default_clients(
            fixtures_dir=_fixtures_dir(),
            retry_attempts=2,
        )
        executor = Executor(registry)

        try:
            state = executor.execute(
                run_id,
                plan,
                context={
                    "sku": plan.sku,
                    "prompt": task["prompt"],
                    "user_permissions": user_permissions,
                },
                on_event=on_event,
            )
        except Exception:  # noqa: BLE001 - 兜底，避免后台任务静默崩溃
            _fail(conn, run_id, "Agent 执行过程中发生未预期错误。")
            return

        executed = sum(1 for step in state.steps if step.status == "success")
        token_cost = int(plan.prompt_tokens) + executed * 5

        if state.status == "completed":
            conn.execute(
                """
                UPDATE runs
                SET status = ?, result_json = ?, token_cost = ?, finished_at = ?, error = NULL
                WHERE id = ?
                """,
                (
                    "completed",
                    database.encode_json(redact(state.result or {})),
                    token_cost,
                    database.now_iso(),
                    run_id,
                ),
            )
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                ("completed", database.now_iso(), run["task_id"]),
            )
            conn.commit()
        else:
            _fail(conn, run_id, state.error or "Agent 执行失败。", token_cost=token_cost)


def _fail(conn, run_id: str, message: str, token_cost: int = 0) -> None:
    run = conn.execute("SELECT task_id FROM runs WHERE id = ?", (run_id,)).fetchone()
    conn.execute(
        """
        UPDATE runs
        SET status = ?, error = ?, token_cost = ?, finished_at = ?
        WHERE id = ?
        """,
        ("failed", message, token_cost, database.now_iso(), run_id),
    )
    if run is not None:
        conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
            ("failed", database.now_iso(), run["task_id"]),
        )
    conn.commit()
