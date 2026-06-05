from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from agentops_assessment.agent.fake_llm import FakeLLM

SKU_PATTERN = re.compile(r"SKU-[A-Za-z0-9]+", re.IGNORECASE)

# 明确表达"只读分析、不要写入"的意图。
ANALYSIS_ONLY_PATTERNS = [
    re.compile(r"只\s*分析"),
    re.compile(r"仅\s*分析"),
    re.compile(r"不\s*创建"),
    re.compile(r"不\s*要\s*创建"),
    re.compile(r"不\s*生成.*草稿"),
    re.compile(r"不\s*需要.*审批"),
    re.compile(r"analysis\s*only", re.IGNORECASE),
    re.compile(r"do\s*not\s*create", re.IGNORECASE),
]

# 表达需要走 OA 审批写入的意图。
APPROVAL_PATTERNS = [
    re.compile(r"审批"),
    re.compile(r"补货"),
    re.compile(r"草稿"),
    re.compile(r"approval", re.IGNORECASE),
    re.compile(r"replenish", re.IGNORECASE),
]


@dataclass(frozen=True)
class PlanStep:
    id: str
    tool_name: str
    description: str
    input_template: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Plan:
    sku: str | None
    intent: str
    steps: list[PlanStep]
    prompt_tokens: int = 0


def extract_sku(text: str) -> str | None:
    match = SKU_PATTERN.search(text or "")
    return match.group(0).upper() if match else None


def detect_intent(prompt: str) -> str:
    text = prompt or ""
    if any(pattern.search(text) for pattern in ANALYSIS_ONLY_PATTERNS):
        return "analysis_only"
    if any(pattern.search(text) for pattern in APPROVAL_PATTERNS):
        return "wants_approval"
    return "analysis"


class Planner:
    def __init__(self, llm: FakeLLM | None = None) -> None:
        self.llm = llm or FakeLLM()

    def create_plan(self, prompt: str, context: dict[str, Any] | None = None) -> Plan:
        """为业务请求创建多步骤确定性工具计划。

        从 prompt 解析 SKU 与业务意图，覆盖 ERP、BI、知识库、供应商风险，
        并在需要写入审批时追加 OA 步骤。不写死任何具体 SKU / 用户 / 样例 prompt。
        """
        context = context or {}
        completion = self.llm.complete(prompt)
        prompt_tokens = int(completion.get("prompt_tokens", 0)) + int(
            completion.get("completion_tokens", 0)
        )

        sku = context.get("sku") or extract_sku(prompt)
        intent = detect_intent(prompt)

        steps: list[PlanStep] = [
            PlanStep(
                id="erp_inventory",
                tool_name="erp.get_inventory",
                description="读取 ERP 库存与安全库存。",
                input_template={"sku": "{{sku}}"},
            ),
            PlanStep(
                id="bi_sales",
                tool_name="bi.get_sales",
                description="读取 BI 销售与 14 天预测需求。",
                input_template={"sku": "{{sku}}"},
            ),
            PlanStep(
                id="knowledge_search",
                tool_name="knowledge.search",
                description="检索库存与审批处理规则，返回可追溯引用。",
                input_template={"query": "{{prompt}}"},
            ),
            PlanStep(
                id="supplier_risk",
                tool_name="supplier.get_risk",
                description="评估供应商交付风险。",
                input_template={"supplier_id": "{{supplier_id}}"},
            ),
        ]

        if intent == "wants_approval":
            steps.append(
                PlanStep(
                    id="oa_approval",
                    tool_name="oa.create_approval_draft",
                    description="在权限与策略允许时创建补货审批草稿。",
                    input_template={
                        "sku": "{{sku}}",
                        "approval_type": "inventory_replenishment",
                    },
                )
            )

        return Plan(sku=sku, intent=intent, steps=steps, prompt_tokens=prompt_tokens)
