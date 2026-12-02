# 设计审计（第二轮，2026-12-02）

**状态：** 只读审计，未改代码、未运行付费评测。发现已记入 `docs/worklog.md` 待办。

**范围：** 主链、Planner/分流、Data/SQL、Knowledge/RAG、上下文、记忆、Reviewer/发布、模型网关、工具运行时、文档可见性、评测与 R3 计划。

**方法：** 按四类模式找：
1. 同一个决定在两个以上地方做；
2. 固定“先 A 不行再 B”的升级/降级顺序；
3. 固定阈值/策略，没有测量或复评条件；
4. 文档、worklog、代码三处说法不一致。

**没做的：** 没有逐行读 38k 行；未深入前端、附件入库、记忆平台内部、全部迁移。上一轮工具模块的 16 条不重复列出，只在相关处引用。

---

## P0：正确性 / 安全

### 1. 确定性校验没有参与发布决策

**位置：** `backend/app/modules/workflow/tasks.py:524-570`、`backend/app/modules/workflow/lifecycle/publication.py:35-90`、`backend/app/modules/reporting/reviewer_agent.py:511-539`

**现象：**
- `_save_workflow_result` 计算 `deterministic_validation`，但只把它写进 `result_data`；
- `decide_completion` 的参数只有 `final_answer / terminal_outcome / review_status / report / company_id`，**没有** `deterministic_validation`；
- Reviewer 的 data_only 分支在 `_validate_final_answer` 失败时，只把 `answer` 换成安全文案，**没有把 `report.status` 降为 `partial`**，`review_status` 仍是 `completed`。

**后果：** 一条 data_only 报告如果 `numbers_valid=False`，仍可能以 `completed` 发布；账本里 `deterministic_validation.status` 是 `failed`，但 `publication` 是 `published`。这违反“最终能否发布由确定性校验决定”。

**修法：** `decide_completion` 增加 `deterministic_validation` 参数；`failed` 一律不发布（`partial` 或 `not_published`）。data_only 分支校验失败时同步把 `report.status` 改为 `partial`。补一条“numbers_valid=False 不得 published”的测试。

### 2. 分流事实用 UTC 日期

**位置：** `backend/app/modules/workflow/orchestration/dispatch.py::DispatchContext.build`

**现象：** 用 `datetime.now(UTC).date()` 抽取问题事实；项目其他地方用 `business_today()`（Asia/Shanghai）。

**后果：** 凌晨 0～8 点，UTC 还是前一天；“今天/本月/最近”的事实错一天，`period_unanchored` 可能选错层，最终答案期间也可能错。

**修法：** 改用 `business_today()`，或由任务注入业务日期；加一条跨时区边界测试。

### 3. 错误分类有三张表

**位置：** `backend/app/modules/runtime/tools/errors.py`、`backend/app/modules/workflow/orchestration/router.py:16-26`、`backend/app/modules/workflow/orchestration/nodes/data.py:195-255`

**现象：**
- `errors.py` 说“唯一分类表”；
- `router.py` 另有 `RETRYABLE_DATA_CODES`、`RETRYABLE_KNOWLEDGE_CODES`；
- `data.py` 另有一份 `retryable` 集合和 `NodeOutcome` 映射。

**后果：** 新增一个 INFRA 码到 `errors.py`，router 不会自动重试；`sql_generation_invalid_output` 在 router 里可重试，在 `errors.py` 里没有，默认归 INFRA。同一个错误，工具层、节点层、工作流层结论不同。

**修法：** 保留 `errors.py` 一张表；router/data 从 `ErrorClass` 派生“可修复/可重试/终止”。加一条“新增码自动被三层识别”的测试。

### 4. 文档可见性四处重复

**位置：**
- `backend/app/modules/runtime/tools/authorization.py:46`
- `backend/app/tool_service/documents.py:25`
- `backend/app/modules/reporting/citation_validation.py:11`
- `backend/app/tool_service/history.py:69`

**现象：** 每条路径都自己查 `company_id` + `min_view_role` + `retired_at`。

**后果：** 加一条新规则（文档状态、生效日期、租户标签）只改一处，其他路径会多给或少给；报告可读、doc_read、引用校验可能对同一份文档给出不同结论。

**修法：** 一个 `visible_document_ids(db, company_id, role, ids)`；引用校验先 chunk→document，再调用它。

---

## P1：设计 / 重复

### 5. 温度未冻结，且全局 0.2

**位置：** `backend/app/core/config/model.py:22`、`backend/app/modules/workflow/repository.py:104-116`、`backend/app/core/gateway/deepseek.py:73`

**现象：** `model_policy_snapshot` 没有 `temperature`；网关每次读 `settings.llm_temperature=0.2`。所有节点共用 0.2。

**后果：** 运行中改环境变量会影响后续节点，违反“任务配置冻结”；Planner/SQL/裁判/抽取这些需要确定性的节点也吃到 0.2。

**修法：** 加 `frozen_temperature`，写进任务快照；R5 G2/G3 按节点配置：确定性节点 0，回答/报告 0.2。

### 6. 重试六层，没有归属表

**位置：** `data_max_attempts=2`、`planner_max_attempts=2`、`tool_runtime._RETRIES=1`、`tool_loop` rounds/repairs、`MAX_EXTERNAL_RETRIES=2`、Celery `max_retries=3`、网关 fallback。

**后果：** 一次瞬时失败可能被多层重试；预算挡住模型费用，但挡不住总延迟；排障时不知道谁在重试。

**修法：** 一张“失败类别 → 唯一重试层 → 上限”表，再加任务级总尝试/截止时间。

### 7. 发布状态在三个地方决定

**位置：** `publication.py:35`、`tasks.py:577`、`reviews/service.py`、`tasks._publish_approved_draft`

**后果：** 新增终态或规则要改三处；`awaiting_review` 被两处写，状态和消息可能不一致。

**修法：** 一张状态转换表（计划 B10），所有写入者调用同一个函数。

### 8. `model_tool_mode` 被解释两次

**位置：** `toolsets.py:68`（bool）、`dispatch.py:138`（off/enforce）

**后果：** 新增模式只改一处，planner 和 data/knowledge 判断不同。

**修法：** 一个函数返回模式，布尔值由它派生。

### 9. T9 的“升级”说法三处不一致

**位置：** 计划 T9 行、`docs/worklog.md` 2026-12-01 T9 段、`dispatch.py` 当前代码

**现象：**
- 计划写“升级只认特定失败原因”；
- worklog 写 `should_escalate`、允许 `sql_semantic_unsupported`/`query_contract_incomplete` 升级；
- 当前代码 T9b-1/T9b-2 已删除固定路线失败升级，只记 `suspected_misroute`。

**后果：** 下一个人按计划或 worklog 实现，会做出一个不存在的升级；或者以为已升级，实际没有。

**修法：** 以当前代码为准更新计划和 worklog；若保留升级，写成显式的 `should_escalate` 表并测试；若不保留，删掉旧说法。

### 10. 修复轮永远退回固定层

**位置：** `nodes/data.py`、`nodes/knowledge.py` 的 `routing_feedback is None` 判断；测试 `test_repair_round_is_not_dispatched`

**后果：** 第一轮是模型自选，修复轮却丢掉工具循环，可能用更弱的路径修多步错误。

**修法：** 在 `routing_feedback` 里带上已执行层，修复轮沿用；若刻意退回，写明原因并测量。

### 11. 模板匹配是一张会长的词表

**位置：** `backend/app/modules/analysis/data/template_matching.py:17-40`

**后果：** 新问法容易误命中或漏命中；负词表越加越长，模板一多就冲突。

**修法：** 短期标 `shortcut:` + “不确定回退固定”测试；R7 语义层后由模板元数据驱动。

### 12. 语义复核对所有任务常开

**位置：** `graph.run_analysis(semantic_review_enabled=True)`；Planner、Data、Reviewer 都使用。

**后果：** 简单问题也要 planner 复核 + SQL 复核 + 证据复核，至少多 3 次模型调用；费用和延迟固定增加，没有按风险分级。

**修法：** 按风险/证据复杂度分级：低风险跳过，高风险保留；用同题对照证明质量不降。

### 13. 记忆召回全表扫描

**位置：** `backend/app/modules/memory/service.py::select_planner_memories`

**现象：** `query.all()` 把所有 active 记忆读出来，再在 Python 里打分排序。

**后果：** 记忆一多，每个任务都全量加载；计划 M4“数据库限量召回”尚未做。

**修法：** 先硬过滤 + 数据库限量/索引召回，再在 Python 精排；目标是 1 万条下选取低于 50ms。

### 14. 引用校验 N+1 查询

**位置：** `backend/app/modules/reporting/citation_validation.py`

**现象：** 每个 citation 单独查一次 chunk + document。

**后果：** 引用多的报告查询次数线性增长；在大报告或慢库上延迟明显。

**修法：** 一次 `IN` 查询取回所有 chunk，再在内存里判断；保留逐条原因用于错误信息。

### 15. 会话长期约束靠固定正则

**位置：** `backend/app/modules/conversations/service.py::find_standing_constraints`

**现象：** 用固定词表（只看/不要/以后/后面都/接下来都……）识别长期约束。

**后果：** “往后都按这个来”“之后统一按……”这类说法会漏；漏了就把长期约束当一次性要求。

**修法：** 短期补测试覆盖常见说法；长期走 C6 结构化状态，不靠词表。

### 16. 工具等待时间和数据库超时靠人工约定

**位置：** `runtime/tools/catalog.py` 的 `timeout_ms`、`runtime/schemas.py` 的 `ToolPolicy` 超时

**后果：** 新工具把等待设得比数据库超时短，worker 会先报“服务不可用”，而不是 SQL 超时；错误分类和用户体验都错。

**修法：** 启动校验 `tool.timeout_ms > sql/rag 策略超时`；不满足拒绝启动。

### 17. `tool_service_enabled` 检查两次

**位置：** `tool_runtime.py:316`、`toolsets.py:127`

**后果：** 两处不一致时，工具会展示但无法执行，循环按 `unavailable` 停止。

**修法：** 一个访问函数，两处共用。

### 18. 角色检查分散

**位置：** `organizations/access.py:70`、`runtime/tools/permissions.py`、`documents/repository.py:77`

**后果：** 加新角色只改一张表，API/工具/文档三条路径行为不同。

**修法：** 一张角色表，API 也从它派生。

---

## P2：计划 / 评测 / 文档

### 19. 评测题集多数仍是 draft

**位置：** `backend/tests/fixtures/evaluation_*`；计划 R6/R7/R8 的通过线。

**现象：** SQL 24、检索 45+12、支持 24、长对话 51 等多数是 `draft_pending_user_review`；只有路由 39 和留出 43 是 confirmed/frozen。

**后果：** `22/24`、`52/57` 这些门槛建立在未审核的预期上；改一条预期就会改结论。

**修法：** 先逐题审核并冻结，再谈通过线；留出集只测量，不参与调参。

### 20. T15/T12 的配额和阈值先于测量

**位置：** 计划 T15（每层 10 题）、T12（15 个工具/5 个百分点）、T8（“大结果”）

**后果：** 小样本下 5 个百分点可能是噪声；“每层 10 题”会逼出凑数题；“大结果”没有阈值/TTL。

**修法：** T15 按规则/失败原因覆盖；T12 用基线置信区间；T8 先定义阈值、TTL、句柄丢失行为。

### 21. T15 标签如果手写，会变成第二份分流规则

**位置：** 计划 T15“判据即 T9 分流规则”

**后果：** T9 表一改，标签就漂移；题目标模板、代码走多步。

**修法：** 标签由 `select_dispatch` 生成并冻结 `rule`；加测试“标签必须与当前分流表一致”。

### 22. R3 段验收的“3 个工具”已经过时

**位置：** 计划 R3 段验收

**现象：** 现在工具目录已有 20 个定义，其中 12 个运行时工具；验收还写“3 个工具都经 MCP 服务”。

**修法：** 改成“所有声明 `transport=mcp` 的运行时工具都经服务；最初的 3 个工具包含在内”。

### 23. 计划 R3 的“新增工具只改一处”与 T3b 的“4 处”不一致

**位置：** 计划 R3 段验收 vs T3b/T11a

**后果：** 读者不知道承诺是 1 处还是 4 处；T11a 实测是 4 处。

**修法：** 统一写成“登记、实现、结果转换、工具集配置 4 处”。

---

## 结论

最该先修的是 **1（发布门禁）**，因为它直接违反“确定性校验决定发布”；其次是 **2（UTC 日期）** 和 **3（错误表）**。其余按 P1/P2 排，先补观测和题集，再谈自动升级/降级和阈值。

**一句话：** 项目的主要风险已经不是“功能没有”，而是同一个决定在多处做、固定策略没有复评条件、文档和代码在分叉。先把决定收成一个点，再谈按情况调整。
