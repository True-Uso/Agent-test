from __future__ import annotations

from collections.abc import Callable
from typing import Any

from agentops_assessment.agent.planner import Plan, PlanStep
from agentops_assessment.agent.state import InMemoryRunStateStore, RunState, StepState
from agentops_assessment.agent.tools import ToolRegistry
from agentops_assessment.integrations.exceptions import IntegrationError
from agentops_assessment.redaction import redact

EventSink = Callable[[str, str | None, dict[str, Any]], None]

# 触发补货审批的策略阈值（来自库存处理规则）。
MIN_STOCK_GAP = 30
MIN_SALES_IMPACT_USD = 5000
OA_WRITE_PERMISSION = "oa:approval:write"


class Executor:
    def __init__(
        self,
        registry: ToolRegistry,
        state_store: InMemoryRunStateStore | None = None,
    ) -> None:
        self.registry = registry
        self.state_store = state_store or InMemoryRunStateStore()

    def execute(
        self,
        run_id: str,
        plan: Plan,
        context: dict[str, Any],
        on_event: EventSink | None = None,
    ) -> RunState:
        """按计划执行工具链，持久化步骤状态并汇总最终业务结果。

        - 渲染每步入参（支持引用前序步骤输出，如 supplier_id）。
        - 受权限保护的 OA 写操作在缺权限或不满足策略时跳过，不产生草稿。
        - 所有写入事件的载荷都先脱敏。
        - 集成层真实失败时进入可解释的 failed，不向外暴露堆栈。
        """
        state = RunState(
            run_id=run_id,
            status="running",
            steps=[
                StepState(step_id=step.id, tool_name=step.tool_name, status="pending")
                for step in plan.steps
            ],
        )
        self.state_store.save(state)

        emit = on_event or (lambda *_args, **_kwargs: None)
        steps_by_id = {step.step_id: step for step in state.steps}

        render_ctx: dict[str, Any] = {
            "sku": plan.sku or context.get("sku"),
            "prompt": context.get("prompt", ""),
        }
        user_permissions: list[str] = list(context.get("user_permissions", []))
        outputs: dict[str, dict[str, Any]] = {}

        for plan_step in plan.steps:
            step_state = steps_by_id[plan_step.id]

            if plan_step.tool_name == "oa.create_approval_draft":
                decision = self._oa_decision(outputs, user_permissions)
                if not decision["allow"]:
                    step_state.status = "skipped"
                    payload = {
                        "tool_name": plan_step.tool_name,
                        "reason": decision["reason"],
                    }
                    if decision.get("missing_permissions"):
                        payload["missing_permissions"] = decision["missing_permissions"]
                    emit("tool.skipped", plan_step.tool_name, payload)
                    self.state_store.save(state)
                    continue

            args = self._render_args(plan_step, render_ctx, user_permissions)

            try:
                raw_output = self.registry.call(plan_step.tool_name, args)
            except IntegrationError as exc:
                step_state.status = "failed"
                step_state.error = self._safe_error(plan_step.tool_name, exc)
                state.status = "failed"
                state.error = step_state.error
                emit(
                    "tool.call",
                    plan_step.tool_name,
                    {
                        "tool_name": plan_step.tool_name,
                        "input": redact(self._summarize_args(args)),
                        "status": "failed",
                        "attempts": self.registry.last_call_attempts.get(plan_step.tool_name, 1),
                        "error": step_state.error,
                    },
                )
                self.state_store.save(state)
                return state
            except Exception as exc:  # noqa: BLE001 - 转成可解释错误，不外泄堆栈
                step_state.status = "failed"
                step_state.error = self._safe_error(plan_step.tool_name, exc)
                state.status = "failed"
                state.error = step_state.error
                emit(
                    "tool.call",
                    plan_step.tool_name,
                    {
                        "tool_name": plan_step.tool_name,
                        "input": redact(self._summarize_args(args)),
                        "status": "failed",
                        "error": step_state.error,
                    },
                )
                self.state_store.save(state)
                return state

            clean_output = redact(raw_output)
            outputs[plan_step.id] = clean_output
            step_state.status = "success"
            step_state.output = clean_output

            if plan_step.tool_name == "erp.get_inventory":
                supplier_id = clean_output.get("supplier_id")
                if supplier_id:
                    render_ctx["supplier_id"] = supplier_id

            emit(
                "tool.call",
                plan_step.tool_name,
                {
                    "tool_name": plan_step.tool_name,
                    "input": redact(self._summarize_args(args)),
                    "output": self._summarize_output(plan_step.tool_name, clean_output),
                    "status": "success",
                    "attempts": self.registry.last_call_attempts.get(plan_step.tool_name, 1),
                },
            )
            self.state_store.save(state)

        state.result = redact(self._build_result(plan, outputs))
        state.status = "completed"
        self.state_store.save(state)
        return state

    def _render_args(
        self,
        step: PlanStep,
        render_ctx: dict[str, Any],
        user_permissions: list[str],
    ) -> dict[str, Any]:
        args: dict[str, Any] = {}
        for key, value in step.input_template.items():
            args[key] = self._render_value(value, render_ctx)
        if step.tool_name == "knowledge.search":
            args["user_permissions"] = user_permissions
            args.setdefault("top_k", 3)
        return args

    @staticmethod
    def _render_value(value: Any, render_ctx: dict[str, Any]) -> Any:
        if isinstance(value, str) and value.startswith("{{") and value.endswith("}}"):
            key = value[2:-2].strip()
            return render_ctx.get(key)
        return value

    def _oa_decision(
        self,
        outputs: dict[str, dict[str, Any]],
        user_permissions: list[str],
    ) -> dict[str, Any]:
        if OA_WRITE_PERMISSION not in user_permissions:
            return {
                "allow": False,
                "reason": "missing_permission",
                "missing_permissions": [OA_WRITE_PERMISSION],
            }
        erp = outputs.get("erp_inventory", {})
        bi = outputs.get("bi_sales", {})
        stock_gap = erp.get("stock_gap")
        if stock_gap is None and erp:
            stock_gap = erp.get("safety_stock", 0) - erp.get("current_stock", 0)
        sales_impact = bi.get("sales_usd_14d", 0)
        is_risk = bool(erp) and erp.get("current_stock", 0) < erp.get("safety_stock", 0)
        meets_threshold = (stock_gap or 0) >= MIN_STOCK_GAP or (sales_impact or 0) > MIN_SALES_IMPACT_USD
        if not (is_risk and meets_threshold):
            return {"allow": False, "reason": "policy_threshold_not_met"}
        return {"allow": True, "reason": "approved"}

    def _build_result(self, plan: Plan, outputs: dict[str, dict[str, Any]]) -> dict[str, Any]:
        erp = outputs.get("erp_inventory", {})
        bi = outputs.get("bi_sales", {})
        knowledge = outputs.get("knowledge_search", {})
        supplier = outputs.get("supplier_risk", {})
        oa = outputs.get("oa_approval", {})

        stock_gap = erp.get("stock_gap")
        if stock_gap is None and erp:
            stock_gap = erp.get("safety_stock", 0) - erp.get("current_stock", 0)

        supplier_risk = {}
        if supplier:
            supplier_risk = {
                "supplier_id": supplier.get("supplier_id"),
                "risk_level": supplier.get("risk_level"),
                "lead_time_days": supplier.get("lead_time_days"),
                "recommended_buffer_days": supplier.get("recommended_buffer_days"),
            }

        result: dict[str, Any] = {
            "sku": plan.sku,
            "warehouse": erp.get("warehouse"),
            "stock_gap": stock_gap,
            "current_stock": erp.get("current_stock"),
            "safety_stock": erp.get("safety_stock"),
            "forecast_units_next_14d": bi.get("forecast_units_next_14d"),
            "stockout_risk": bi.get("stockout_risk"),
            "supplier_risk": supplier_risk,
            "citations": knowledge.get("citations", []),
        }

        if oa and oa.get("approval_draft_id"):
            result["recommended_action"] = "create_replenishment_approval"
            result["approval_draft_id"] = oa["approval_draft_id"]
        elif erp and erp.get("current_stock", 0) < erp.get("safety_stock", 0):
            result["recommended_action"] = "recommend_replenishment"
        else:
            result["recommended_action"] = "monitor_stock"

        return result

    @staticmethod
    def _summarize_args(args: dict[str, Any]) -> dict[str, Any]:
        summary = dict(args)
        summary.pop("user_permissions", None)
        return summary

    @staticmethod
    def _summarize_output(tool_name: str, output: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "knowledge.search":
            return {
                "citation_count": len(output.get("citations", [])),
                "filtered_doc_ids": output.get("filtered_doc_ids", []),
            }
        if tool_name == "oa.create_approval_draft":
            return {"status": output.get("status"), "created": True}
        return output

    @staticmethod
    def _safe_error(tool_name: str, exc: Exception) -> str:
        if isinstance(exc, KeyError):
            return f"{tool_name} 找不到对应业务数据。"
        if isinstance(exc, IntegrationError):
            return f"{tool_name} 集成调用失败，已重试仍未成功。"
        return f"{tool_name} 执行失败。"
