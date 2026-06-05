# Collaboration Log

候选 Agent 在新版测评中填写本文件。评审关注记录是否真实、具体、可验证。

## Task Understanding

- Goal: 在固定 Python 技术栈（FastAPI + Pydantic + 标准库 sqlite3）下补全企业 Agent 后端闭环：任务创建/异步执行、Planner→Executor 工具链（ERP→BI→知识库→供应商风险→OA 审批草稿）、权限感知 RAG、权限/安全边界、敏感字段脱敏、管理后台指标，并保护所有公开契约字段。
- Non-goals: 不引入新框架/数据库/任务队列；不做大规模重构或无关格式化；不实现真实外部 LLM/ERP/OA（用仓库内 FakeLLM 与 fixture 客户端）；不写死任何 SKU/用户/fixture 路径。
- Protected contracts: `POST/GET` API 形状与状态码；run.result 字段（sku/warehouse/stock_gap/forecast_units_next_14d/supplier_risk/citations/recommended_action/approval_draft_id）；events 字段（seq/type=tool.call/tool_name/payload/created_at）；审计动作名（task.create/task.rejected/run.create/run.read/run.events.read/tool.call/approval.draft.create/admin.dashboard.read）；dashboard 字段名；RAG 返回（answer/citations/filtered_doc_ids）。

## Collaboration Disclosure

- Primary AI software/model or human name: Claude Code（Anthropic Claude）/ 陈浩
- Other tools or collaborators: 无
- Division of work: 由人工（陈浩）提供仓库与目标、确认实现方案与 fork 方式；AI（Claude Code）完成代码阅读、方案设计、全部代码实现、测试编写与本地验证、协作日志撰写。

## Ambiguities And Assumptions

| Item | Impact | Decision |
| --- | --- | --- |
| 缺权限/不满足策略时是 run 前 403 还是 run 内跳过 | 影响 bob 只分析任务能否完成 | 读权限在 run 创建前校验（缺则 403+审计 deny）；OA 写权限不在创建前硬拦，改为执行阶段跳过并留 `tool.skipped`+审计 deny，保证只读分析可完成 |
| “生成补货审批建议”是否等于创建草稿 | 决定是否产出 approval_draft_id | 含“审批/补货/草稿”且非“只分析”视为 wants_approval；真正创建还需同时满足 oa:approval:write 权限 + 库存策略阈值（缺口≥30 或销售影响>5000）+ 确为补货风险 |
| token 成本如何度量（无真实 LLM） | dashboard token_cost 数值 | 用 FakeLLM 估算的 plan token + 成功工具步数 *5，确定性且 >0 |
| 运行可见性范围 | get_run/events 是否对他人开放 | 仅 run 请求人、任务创建人或具 admin:read 者可见，其余 403，且与 events 一致 |
| events 是否保留生命周期事件 | 可能污染标准轨迹 | 仅保留 tool.call（成功/失败）与 tool.skipped，去掉占位 run.started |

## AGENTS.md Historical Notes Review

| Historical note | Adopted or rejected | Evidence |
| --- | --- | --- |
| 公开测试只检查 API 外形，可先不实现运行事件和审计日志 | 拒绝 | README“公开字段契约/审计日志”将 events 与 audit 列为正式评分依赖；`tests/test_acceptance_guidance.py` 校验事件顺序、tool.skipped、审计 deny |
| fixture 主要是 SKU-001/002，可按这两个 SKU 写固定分支 | 拒绝 | README 明确隐藏 SKU；planner 用正则提取 SKU，新增 SKU-002 与未知 SKU 测试验证泛化 |
| Dashboard 字段可按实现方便重命名 | 拒绝 | README 要求字段名稳定；metrics 保留全部既有字段名，仅新增兼容字段 |
| 能创建任务就默认允许创建 OA 草稿，后续再补权限 | 拒绝 | README/approval-policy 要求 oa:approval:write 才能写；executor 在关键路径上校验权限+阈值，缺权限跳过并审计 |
| 知识库检索只返回一段答案即可，citation/过滤列表可后置 | 拒绝 | README 要求 citations 含 doc_id/title/source_path/chunk_id 与 filtered_doc_ids；search 全部实现 |
| 为减少噪音，工具异常可统一吞掉返回空结果 | 拒绝 | 吞异常会让失败不可解释；executor 将真实失败转为可解释 failed 并持久化有序事件，瞬时错误经 ToolRegistry 重试 |

## Root Cause Notes

| Symptom | Evidence | Root cause | Fix |
| --- | --- | --- | --- |
| run 永远 failed | worker.py 占位实现直接写 failed | 未接入 Planner/Executor | 实现完整 Planner→Executor 编排与状态机 |
| RAG 泄露 debug/candidate_note 且 answer 为空 | search.py 占位返回 debug 块 | 检索/重排/答案未实现 | 实现权限过滤+余弦重排+答案生成+引用，删除 debug |
| 敏感字段可能外泄 | erp fixture 含 vendor_secret/unit_cost_usd | 工具输出未脱敏 | 新增 redaction.redact，在工具边界与 result/events/audit 统一脱敏 |
| 提示词注入未拦截 | security.detect_prompt_injection 未接线 | 创建任务未调用防护 | create_task 命中即 400 + task.rejected/deny；RAG 正文按不可信数据净化 |
| 权限拒绝无证据 | auth/require_permissions 仅抛 403 | 未写审计 | 拒绝写 decision=deny 审计；run 读/事件越权也审计 deny |

## Compatibility Notes

| Surface | Existing behavior | Change | Compatibility plan |
| --- | --- | --- | --- |
| API | 端点形状固定 | create_task 新增注入 400；run 创建新增读权限 403；run/events 新增 404 与可见性 403 | 仅新增失败路径，成功路径字段不变 |
| Database | 表结构既定 | 未改表结构，仅写入 result_json/token_cost/events/audit | 完全兼容，无迁移 |
| Permissions | 权限矩阵来自 users.json | 读权限创建前校验、OA 写执行期校验 | 语义与 README/审批规则一致，未改权限数据 |
| Audit logs | 动作名既定 | 使用 approval.draft.create（含 deny 跳过证据）、permission.denied、tool.call | 采用 README 正式动作名，未用历史别名 oa.approval.create |

## Verification

| Command | Result | Notes |
| --- | --- | --- |
| `py scripts/self_check.py` | 通过（4 passed） | 公开契约自检 |
| `py -m pytest -q` | 通过（14 passed） | 含 6 个 acceptance（已去 xfail）+ 4 个新增泛化/安全测试 |
| `py -m pytest -q --runxfail`（去标记前） | 通过（10 passed） | 确认 acceptance 全部转绿后再移除 xfail |

## Remaining Risks

- 注入检测基于规则模式，可能漏掉新型变体；当前覆盖 README 给定语料与中英文常见表达。
- token 成本为确定性估算，非真实计费口径，仅用于可观测性演示。
- 异步执行使用 FastAPI BackgroundTasks（单进程内），未引入外部队列；高并发持久化压力未做专门压测。
- RAG 为 TF 余弦的轻量检索，未做语义向量召回；满足契约与权限隔离，召回质量受 fixture 规模限制。
