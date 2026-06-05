from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import datetime

from agentops_assessment.backend import database


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def build_dashboard(conn: sqlite3.Connection) -> dict:
    task_count = conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
    run_count = conn.execute("SELECT COUNT(*) AS c FROM runs").fetchone()["c"]
    failed_count = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE status = 'failed'"
    ).fetchone()["c"]
    completed_count = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE status = 'completed'"
    ).fetchone()["c"]
    token_cost = conn.execute("SELECT COALESCE(SUM(token_cost), 0) AS c FROM runs").fetchone()[
        "c"
    ]
    # 仅统计真实工具调用（type='tool.call'），不把被跳过的写操作算作调用次数。
    events = conn.execute(
        "SELECT tool_name FROM run_events WHERE tool_name IS NOT NULL AND type = 'tool.call'"
    ).fetchall()
    tool_counts = Counter(row["tool_name"] for row in events)

    skipped_events = conn.execute(
        "SELECT tool_name FROM run_events WHERE tool_name IS NOT NULL AND type = 'tool.skipped'"
    ).fetchall()
    tool_skipped_counts = Counter(row["tool_name"] for row in skipped_events)

    finished_runs = conn.execute(
        """
        SELECT started_at, finished_at
        FROM runs
        WHERE status IN ('completed', 'failed')
          AND started_at IS NOT NULL AND finished_at IS NOT NULL
        """
    ).fetchall()
    durations: list[float] = []
    for row in finished_runs:
        start = _parse(row["started_at"])
        end = _parse(row["finished_at"])
        if start and end:
            durations.append(max(0.0, (end - start).total_seconds()))
    average_run_seconds = round(sum(durations) / len(durations), 3) if durations else 0

    recent_failures = [
        {
            "run_id": row["id"],
            "task_id": row["task_id"],
            "error": row["error"],
            "finished_at": row["finished_at"],
        }
        for row in conn.execute(
            """
            SELECT id, task_id, error, finished_at
            FROM runs
            WHERE status = 'failed'
            ORDER BY COALESCE(finished_at, created_at) DESC
            LIMIT 5
            """
        ).fetchall()
    ]

    queued_count = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE status = 'queued'"
    ).fetchone()["c"]
    running_count = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE status = 'running'"
    ).fetchone()["c"]
    permission_denied_count = conn.execute(
        "SELECT COUNT(*) AS c FROM audit_logs WHERE decision = 'deny'"
    ).fetchone()["c"]

    return {
        "task_count": task_count,
        "run_count": run_count,
        "completed_count": completed_count,
        "failed_count": failed_count,
        "failure_rate": failed_count / run_count if run_count else 0,
        "token_cost": token_cost,
        "average_run_seconds": average_run_seconds,
        "tool_call_counts": dict(tool_counts),
        "tool_skipped_counts": dict(tool_skipped_counts),
        "recent_failures": recent_failures,
        "queue_health": {
            "queued": queued_count,
            "running": running_count,
        },
        "permission_denied_count": permission_denied_count,
        "generated_at": database.now_iso(),
    }
