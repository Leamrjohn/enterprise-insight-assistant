# 模块分组、反方复核、实测主题与计划对账

状态账本在 `docs/audits/production_review/STATE.json`，路径已与仓库真实目录核对对齐。后续若仓库结构调整，只改本文件并在 `STATE.json` 的 `notes` 里写明原因。
设计文档在 `docs/design/enterprise/`，只描述意图；**现状判断一律以真实代码为准**。

## 第 1 阶段：静态审核分组（S01～S12，一组 = 一个只读会话）

### S01 记忆
- 代码：`backend/app/modules/memory/`，`backend/app/tool_service/history.py`，记忆相关迁移 `backend/alembic/versions/`（按 `memory` 搜索），`docs/adr/0002*`（若存在，核对决策与代码是否一致）
- 设计：`03_memory_platform.md`
- 评测：`backend/scripts/evaluation/run_memory_*.py`，`backend/scripts/evaluation/probe_memory_vector_recall.py`
- 重点：记忆怎么写入、怎么分层（短期 / 会话 / 长期 / 语义术语表）、每层的存储结构和淘汰策略；检索方式（关键词 / 向量 / 时间 / 主体），久远记忆能否召回；冲突和过期如何处理；双时态是否真的用于查询；删除是否彻底；投毒和指令注入防护；租户和用户隔离；现有评测集规模和指标是否达到 U7、U8。

### S02 上下文与会话
- 代码：`backend/app/modules/runtime/context/`，`backend/app/modules/runtime/context_budget.py`，`backend/app/modules/runtime/context_measurement.py`，`backend/app/modules/conversations/`
- 设计：`02_context_engine.md`
- 评测：`backend/scripts/evaluation/run_long_conversation_evaluation.py`，`backend/scripts/evaluation/measure_context_baseline.py`
- 重点：上下文由哪些部分组成、优先级和截断规则；多轮对话的摘要和状态如何维护（核对默认开关是否实际开启）；用户约束如何保存、会不会在摘要或截断时丢失（U6）；必要事实是否一定进入上下文（U5）；token 预算和超出时的行为。

### S03 规划与意图识别
- 代码：`backend/app/modules/analysis/planner/`，`backend/app/modules/analysis/agent_protocol.py`，`backend/app/modules/workflow/orchestration/`
- 设计：`09_planner_orchestration.md`
- 评测：`backend/scripts/evaluation/run_planner_route_evaluation.py`，`backend/scripts/evaluation/run_plan_rules_evaluation.py`，`backend/scripts/evaluation/run_dispatch_evaluation.py`，`backend/tests/fixtures/evaluation_routing/`
- 重点：意图如何识别与分流（模板 / 固定 / 模型自选）；歧义、指代、只缺时间 vs 缺核心指标、范围外问题怎么处理；澄清与显式假设机制；跨时区日期基准是否统一；规划失败的兜底；评测集是否覆盖 U2 各类别、规模是否够。

### S04 数据与 SQL
- 代码：`backend/app/modules/analysis/catalog/`，`backend/app/modules/analysis/data/`，`backend/app/modules/analysis/metrics/`
- 设计：`10_data_sql.md`
- 评测：`backend/scripts/evaluation/run_sql_result_evaluation.py`，`backend/scripts/evaluation/measure_schema_selection.py`，`backend/scripts/evaluation/run_p0_sql_*.py`
- 重点：表结构选择与裁剪；SQL 生成、语法树（AST）校验、租户和任务范围限定能否绕过；模板查询与自由 SQL 的血缘及只读事务一致性；超时、结果上限、空结果、多表关联膨胀；指标口径是否统一；U10。

### S05 知识检索与文档
- 代码：`backend/app/modules/knowledge/`，`backend/app/modules/documents/`，`backend/app/tool_service/documents.py`
- 设计：`11_knowledge_rag.md`
- 评测：`backend/scripts/evaluation/run_retrieval_evaluation.py`，`backend/scripts/evaluation/run_support_evaluation.py`
- 重点：切块、索引、混合检索、重排與降级开关；文档可见性规则是否全局唯一（无重复抄写）；版本更新与过期后旧内容是否失效；引用是否可追溯；U9。

### S06 工具平台与 MCP
- 代码：`backend/app/tool_service/`，`backend/app/modules/runtime/tool_loop.py`，`backend/app/modules/runtime/tool_runtime.py`，`backend/app/modules/runtime/tool_guard.py`，`backend/app/modules/runtime/tools/`，`backend/app/modules/runtime/writes/`，`backend/app/modules/analysis/tool_protocol.py`
- 设计：`01_tool_platform.md`
- 评测：`backend/scripts/evaluation/run_tool_selection_evaluation.py`，`backend/scripts/evaluation/run_tool_fault_drill.py`
- 重点：工具定义、登记表与结构校验；调用循环的上限、大结果句柄与终止条件；超时与策略超时关系、重试、幂等、熔断、错误分类层级；失败兜底；MCP 服务的签名鉴权、租户上下文回库复核、传输方式；高风险写类工具（含暂存数据修正提案）的审批与撤销保护；U3、U4。

### S07 模型网关与提示词
- 代码：`backend/app/core/gateway/`，`backend/app/prompts/`，`backend/app/modules/runtime/prompts.py`，`backend/app/modules/runtime/model_governance.py`，`backend/app/core/tokenizer.py`
- 设计：`04_model_gateway_prompts.md`
- 重点：超时、重试、限流、多供应商切换和降级；温度与模型策略是否按任务快照冻结；结构化输出解析失败的处理；预占与结算费用计量、未知费用处理（U12）；提示词版本管理和回归；模型出站与发送内容脱敏。

### S08 任务运行时与工作流
- 代码：`backend/app/modules/workflow/`，`backend/app/core/celery_app.py`，`backend/app/core/heartbeat.py`，`backend/app/core/watchdog.py`，`backend/app/modules/runtime/schemas.py`，`backend/app/utils/`
- 设计：`00_task_runtime_walkthrough.md`
- 重点：任务生命周期、Outbox 发件箱、恢复投递路径、执行租约与进程心跳、检查点；多层重试是否有总归属与总截止时间；重复发布防护；并发和背压；超时和死信；U11、U13。

### S09 审核校验与报告
- 代码：`backend/app/modules/reviews/`，`backend/app/modules/reporting/`，工作流发布判定 `backend/app/modules/workflow/lifecycle/publication.py` 及 `workflow/tasks.py` 保存发布段
- 设计：`12_reviewer_validation.md`
- 重点：Reviewer 和确定性校验的分工；`decide_completion` 是否严格受确定性校验约束；数字校验、引用校验、分析前提与疑似错误数据局限（`suspected_data`）在 `completed` / `partial` 报告上是否自洽；证据链能否追溯到 SQL 结果和文档片段；U1。

### S10 身份、租户、数据库底座、安全与运维脚本
- 代码：`backend/app/modules/identity/`，`backend/app/modules/organizations/`，`backend/app/db/`，`backend/alembic/versions/`（全量表结构与迁移），`backend/app/main.py`，`backend/app/core/security.py`，`backend/app/core/middleware.py`，`backend/app/core/exceptions.py`，`backend/app/core/config/`，`backend/app/core/redaction.py`，`backend/app/modules/input_artifacts/`（核对上传入口是否保持冻结），`backend/scripts/ops/`，`backend/scripts/security/`，`backend/scripts/db/`，`scripts/`
- 设计：`05_configuration.md`，`06_security_identity.md`
- 重点：认证、角色权限表是否统一、`RLS` 行级安全策略覆盖面（对照 `alembic/versions/` 与 `db/` 逐表核对是否启用并强制 `ENABLE + FORCE`）；连接池与事务边界；运维脚本（如 `apply_data_fixes.py`）跨库写入的原子性与安全护栏；配额和限流；密钥与配置启动校验；审计日志；数据保留和级联删除。

### S11 可观测性、工程与评测体系
- 代码：`backend/app/modules/observability/`，`backend/app/core/logging.py`，`backend/app/core/tracing.py`，`backend/app/modules/evaluation/`，`backend/scripts/evaluation/`，`backend/scripts/ci/`，`backend/scripts/deps/`，`ops/`，`.github/workflows/`，`docker-compose*.yml`，`backend/pyproject.toml`，`pyrightconfig.json`
- 设计：`07_observability_operations.md`，`08_engineering.md`，`13_evaluation.md`
- 重点：U1～U13 能否从运行数据真实算出来；告警规则与缺数检查；CI 回归门禁覆盖哪些指标與分层规则；评测题集有多少仍是草稿（`draft`）未冻结、留出集是否严格隔离不参与调参（U14）。

### S12 前端与前后端接口契约
- 代码：`frontend/src/`（`App.tsx`，`api.ts`，`types.ts` 及测试、样式），`frontend/package.json`，`backend/app/api/`
- 设计：`14_api_frontend.md`
- 重点：提交问题后 ≤ 2s 受理反馈与轮询/流式进度展示（U11）；前后端任务终态（`completed`、`partial`、`awaiting_review`、`failed` 等）和错误码映射是否一一对应、前端有无静默吞错；报告中的证据引用、限制说明与待人工审批状态在界面上是否清晰区分；登录过期与切换公司时的本地缓存清理。

---

## 第 2 阶段前半：反方证伪与跨模块复核（V01，零费用）

- 输入：`AUD/out/static/S01.md` ～ `AUD/out/static/S12.md`
- 输出：`AUD/out/verify/challenged.md`
- 重点：① 针对所有 `P0` 和 `P1-缺陷` 候选条目，回到源码核查上下游调用链与分层边界，剔除“把不同层的表强行合一”或“上游已拦截但单组没看见”的伪问题；② 专门检查跨组边界（S03 分流 ↔ S08 状态保存 ↔ S09 发布校验 ↔ S12 前端展示）；③ 汇总去重后的待实测清单，分配给 D1～D7。

## 第 2 阶段后半：实测主题（D1～D7，按 `max_usd` 门禁执行）

| ID | 主题 | 对应指标 | 优先用的现有脚本 |
|---|---|---|---|
| D1 | 记忆召回与安全 | U7 U8 | `run_memory_evaluation` / `run_memory_selection_benchmark` / `run_memory_poisoning_evaluation` |
| D2 | 意图与路由 | U2 | `run_planner_route_evaluation`、`run_dispatch_evaluation`（先 `replay` 回放） |
| D3 | 上下文与约束保持 | U5 U6 | `run_long_conversation_evaluation`（须显式开摘要/状态模式），`measure_context_baseline` |
| D4 | 工具失败与兜底、MCP | U3 U4 | `run_tool_fault_drill`，`run_tool_selection_evaluation`（先 `replay` 回放） |
| D5 | 知识检索与引用支持 | U9 | `run_retrieval_evaluation`，`run_support_evaluation` |
| D6 | SQL 正确性与越权拦截 | U10 | `run_sql_result_evaluation`（先 `replay` 回放），对抗性 SQL 单测 |
| D7 | 端到端、延迟、成本、恢复 | U1 U11 U12 U13 | `run_smoke_tests`，`run_business_evaluation`，Worker 中断恢复演练 |

---

## 第 3 阶段：后续计划对账、总报告与防坑学习卡（S13 + RPT）

### S13 后续计划与设计对账
- 输入：`docs/plan/complete_plan_2026-11-07.md`（重点审未完结的 R5～R11 段及全局收口）、`docs/design/enterprise/*.md`、`docs/worklog.md` 尾部遗留项、`AUD/out/verify/challenged.md`、`AUD/out/measure/D*.md`
- 输出：`AUD/out/plan/S13_plan_review.md`
- 重点：逐条核对已证实缺陷在 R5～R11 中是否被覆盖、工单前提是否过期、前后置依赖是否倒置、验收门槛是否建立在未冻结草稿题或小样本噪声上、有无把代码硬边界误交由提示词把关。

### RPT 最终汇总与学习训练卡
- 输出：`AUD/out/FINAL_REPORT.md`（全局结论、按优先级排序的修复路线图、需用户拍板项）与 `AUD/out/LEARNING_DRILLS.md`（精选 5～8 个跨模块真实漏洞盲猜训练卡，正面仅含 `文件:起止行号` 与故障输入，答案折在末尾）。
