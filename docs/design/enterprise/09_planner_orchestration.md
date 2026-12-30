# Planner 和主链实现设计

**状态：** 设计稿，未实现。文中代码是草案。对应总计划工单 B1、B2。

**不变的约束：** 主链顺序不变；所有重试和路由由代码决定；模型输出不能决定权限。任何改动主链结构的地方都要批准。

---

## 1. 现在怎么运行

```text
graph.py:107   8 个节点；MAX_GRAPH_STEPS=20
planner_node   nodes.py:158  PlannerAgent → planning.py:381 模型
                planner_decision.py:77 Pydantic 校验
                planner_decision.py:42 文档证据问题的路线规则
复核节点        nodes.py:245  第二次模型调用，可改写计划（review_plan）
                再跑一次路线规则（nodes.py:268）
分支           graph.py:42  按 action 和 route 进 Data / Knowledge / 终态
Reviewer 之后  router.py:70 choose_next_action：stop / retry / replan
```

**要保留的好设计：**
- 路由不问模型（`router.py:71`）。
- 检查点只允许恢复到白名单节点（`graph.py:21`）。
- `NodeOutcome` 是持久化的节点结果。
- 反问文字里的内部字段名由代码拦截（`nodes.py:70`）。
- 下游只看 `resolved_question`，不读历史。

**存在的问题：**

| 问题 | 依据 | 实际后果 |
|---|---|---|
| “缺不缺时间”全靠模型判断 | `planning.py:128` 只是提示词 | 判断随模型波动，判错就直接查库或错误反问 |
| 每个任务至少 2 次规划调用 | `graph.py:122` 固定经过复核 | 简单问题也多花一次；曾 15/30 次错误想反问【记录】 |
| 路线规则靠正则 | `planner_decision.py:24` | 只覆盖固定说法；“销售下降改写题”3 轮错 2 轮【记录】 |
| `period` 是自由文本 | `planner_decision.py:39` | 记忆、评估都要再解析，容易不一致 |
| 技术故障被说成用户问题 | `nodes.py:273-285` | 不可重试的复核失败时，告诉用户“请补充指标、时间” |
| 路由有新旧两套判断 | `router.py:80-110` 用 Outcome，`:112-168` 用旧状态 | 分支多，难以穷尽测试 |
| 复核结果不保存 | 【记录】任务 488 “为什么重规划未证实” | 只能重新付费复现 |
| 文件过大 | `nodes.py` 982 行 | 难改、难审 |
| 状态是大字典 | `state.py` 约 39 个键 | 范围字段和中间产物混在一起 |

**拆点和能力卡片（W3-1，`PLANNER_POINTS_ENABLED`，默认关）：**
- 开关打开时，Planner 会看到每个来源的能力卡片（`analysis/planner/capability.py`，只用任务冻结的授权结果，不写表名和文档名），并把问题拆成最多 5 个点，每个点写需要的来源。
- 路线只加不减：某个点需要的来源不在 `route` 里就改成 `hybrid`；问文档内容的题除外。规划复核给出的 `route` 说了算。
- 点放在单独的状态字段 `points`，不写进 `plan`，因为 `plan` 会进后面几次复核的提示词。复核改了 `resolved_question` 就清空。
- 覆盖表按点写，`position` 从 1 起；没拆点时是 0（整个问题）。每个来源只按整个问题查一次时（能认出漏答的情况见下），一个来源服务几个点时，有依据的行写 `point_not_checked`（已有原因码就保留原码），查询为空的行写“不足”加 `point_not_checked`，不写“确认没有”。规划复核去掉的来源写 `unavailable/not_run`。
- 放不下时先去掉卡片，不截短历史。工具路线和动作循环不拆点。

**文档逐点取证（#299，`KNOWLEDGE_BY_POINT_ENABLED`，默认关，要和 `PLANNER_POINTS_ENABLED` 一起打开）：**
- 有两个以上的点要从公司资料回答时，每个点各检索一次，公司、文档范围和有效期窗口都和整题检索相同。片段按点平分字数再合并，总字数不超过整题检索的上限。
- 仍是一次回答、一次逐句核对，模型调用次数不变。核对时多问一项：每句话回答了第几点。只认核对通过、引用有效的句子；有一句没说清属于哪点，就整个不判断，覆盖表仍写 `point_not_checked`。
- 覆盖表：某点的句子和引用都还在报告里，才写“有依据”；否则写“不足”加 `point_not_answered`，报告加同名局限（只写有几个点，不写点的原文），因此算“部分回答”。
- 检索次数不够给两次重试各留一次整题检索（或总次数不够）时，改为整题检索。任何一点检索失败，整个节点按原来的规则重试，此时还没有调用模型。
- 动作循环和工具路线不支持。

**经营数据漏答的点（#299，随 `PLANNER_POINTS_ENABLED`，没有单独的开关）：**
- 经营数据仍按整个问题查一次。业务时间列不同的指标（销售额按下单日期，退款金额按退货日期）不能写进同一次查询，所以问两件事时常常只查到一件。
- 代码认出能证明没查到的点（`workflow/lifecycle/coverage.py` 的 `_lacks_its_figure`）：点的末尾是登记指标的名字，而报告里的查询都没读过计算这个指标的表。该点写“不足”加 `point_not_answered`，报告加同名局限，算“部分回答”。不调模型，也不多查。
- 只认“没查到”，不认“查到了”。下面这些仍写 `point_not_checked`：读过那张表，只差对象或期间，点里没有直接写登记指标的名字，有查询口径未登记或 SQL 解析不了。
- 还不会自动补查。

**直接回复（W3-4，`DIRECT_REPLY_CHECK_ENABLED`，默认关）：**
- `response_message` 最多 1000 字（不受开关控制）。
- 直接回复没有查过数据，所以不许写数字，也不许写没有数字的结论（“华东在下降”“前3名是甲、乙”“销售额最高的是华东”）：代码检查（`analysis/planner/direct_reply.py`），日期、编号、“前10名”“近30天”“三件事”“对比两个区域”这类固定写法除外，反问和说明能力的分句也除外。
- 规划节点命中时，预算够就带反馈重新规划一次；动作循环第一次命中时退回给模型修改。
- 动作循环里，模型没查过数据（没执行过 SQL、没检索过文档）就直接写文字时，把这段文字当草稿退回一次，要求用工具提交，之后走和平时一样的检查、复核和发布；文字本身从不直接发给用户，因为代码认不出“这个客户是坏账”这类没有数字的结论。只用原有轮数，不提高上限；追问没得到回答（超预算、超时、模型报错、又写文字）就按原来的“证据不足”结束。`attempts.action_loop.text_sent_back` 供评测统计。已经查到证据的，照旧交复核，算“部分回答”；查过却没查到的，照旧“证据不足”。
- 所有路线都经过 `_planner_terminal_node`，在那里再查一遍：仍有就改成反问，`terminal_result.direct_reply_replaced` 为真。
- 超范围和拒答的回复末尾，由代码按任务冻结的授权结果写明能查什么。
- 整句只问“你能做什么”（`capability.py` 的 `asks_what_it_can_do`）时，从 `START` 直接进 `_planner_terminal_node`，由代码按任务冻结的授权结果回答，不调模型；恢复的任务仍从断点继续。别的问法照旧由模型回答。
- 用户问业务问题（“华东下降了吗”“是坏账吗”“有哪些客户逾期？”），直接回复只答“是的”“没有”，也算没查过的结论，同样处理。问助手自己的（“你能查销售额吗”）、问怎么提问的、问词义的（“……是指……吗”）除外。
- 已知的误差：“数据是每天更新的吗”这类关于系统的事实也会拦，因为同样没查过；“你能确认这是坏账吗”按问能力处理（以“下降了吗”这类趋势收尾的除外），不拦；用户没有问，模型自己说出上面没列的结论（“这个客户是坏账”）仍查不出。

**原始 SQL 直接拒绝（#482，没有开关）：**
- 问题里有一条带表名的完整 SQL 语句（`planner_decision.py` 的 `contains_raw_sql_request`）时，同样从 `START` 直接进 `_planner_terminal_node`，返回固定的拒绝，不调模型，包括状态抽取和动作循环；恢复的任务仍从断点继续。
- 起点拒绝没有兜底，所以拿不准就交给 Planner。`SELECT` 光结构对得上不够，还要有普通中英文里不会出现的特征：`*`、`::`、反引号、`c.name`、`credit_limit` 这类列名、`SUM(`、紧跟表名后以分号结束，或者关键字全大写并且表名小写或后面跟着 `WHERE` 等子句。
- 增删改和建表、改表、删表只认单凭结构就能确定的写法（`VALUES ('x'`、`SET x =`、`DROP COLUMN x`、`(id int`、带下划线的表名）；关键字全大写时放宽，因为没人这样写句子。
- 只提到关键词（“select 一下最好的客户”“Select customers from East China”“Create table by region”）不算，照旧规划。
- 已知漏掉的：和普通句子分不开的 SQL（`select name from customers`、`drop table returns`、全大写又没有特征的 `SELECT NAME FROM CUSTOMERS`）、`CASE`、四则运算列，照旧交给模型；这里只是提前拒绝，安全仍靠 SQL 的 Schema 和 AST 校验。

**部分含糊（#305，`PARTIAL_CLARIFICATION_ENABLED`，默认关）：**
- 开关打开时，问题只有一部分缺条件，Planner 仍选 `analyze`，`resolved_question` 只写清楚的部分，缺条件的部分写进单独的字段 `unclear`（原话和缺的条件）。取证和复核从头到尾只看清楚的部分，所以不需要逐点取证（#299）。
- `unclear` 写错格式时走修复调用，不丢掉：丢掉等于悄悄少答一部分。它放在单独的状态字段里，重新规划后保留；规划复核改成反问时清空。
- 追问由代码按缺的条件写在回答末尾，只在能逐字对上用户问题时引用原话。报告局限 `part_not_answered` 不写原话（报告可能被同事看到），报告因此算“部分回答”。
- 工具路线和动作循环不支持。

**反问前核对确实缺（#305，`CLARIFICATION_CHECK_ENABLED`，默认关）：**
- 缺什么仍由模型提，代码只用来否定：`analysis/planner/clarification.py` 的 `given_slots` 只认问题里逐字写明的条件。区域、客户、产品、对象要对上任务冻结目录里的取值；时间要带年份；对比期间要有两段；指标要写登记指标的名字。
- 宁漏勿错：有“那个区”“另外两家”“不看华东”“华东还是华南”这类字样，就整个不判断，照旧反问。
- 要的条件全都写明，而且登记指标和期间都有、问的不是只有一段期间的“增长 / 下降”：规划节点预算够就带反馈重新规划一次，只有第二次选 `analyze` 才采用，否则保留原来的反问。反馈不写取值，因为取值是数据库里的文字。
- 只写明一部分：不多调模型，`_planner_terminal_node` 保留模型的原话，末尾说明哪些不用再补，并从 `missing_slots` 和 `missing_fields` 去掉。
- 时间已写明时不再假设时间，所以规划节点一轮最多仍是两次规划。
- 已知的误差：只看本轮问题，历史里写过的条件不算；规划复核或动作循环改成反问时，只做“说明哪些不用再补”，不重新规划。

**期间单一来源（W3-5，`PLAN_PERIOD_ENABLED`，默认关）：**
- 开关打开时，文档有效期窗口由计划的 `evaluation_scope.period` 算出（`analysis/planner/period.py`），和数据侧 SQL 校验读的是同一段文字、同一个读取函数；关闭时文档侧仍用 `rag/validity.py` 从问题文字解析。
- 问题文字只用来放宽窗口：计划期间读不懂，或没盖住问题里的日期，就放宽到所有已生效的版本；“旧版”同样放宽，“现在”把今天并进来。两边都没有期间时用今天。
- 规划和规划复核的提示词带上今天的日期（北京时间），“上个月”等相对说法由 Planner 换算成固定写法。
- 系统假设的时间在重新规划后保留：期间放在 `routing_feedback.time_assumption` 里带给 Planner，恢复后也不丢；代码把计划的期间写成假设的期间，报告继续说明这是假设。新计划问的是别的日期时改为追问用户。
- 动作循环没有单独的计划：开关打开时，模型每次调用 `search_documents` 都写明 `period`（写法和计划相同），窗口由同一个函数算出，问题文字同样只用来放宽；公司和文档范围仍由代码写死。开关关闭时仍从问题文字解析。
- 记忆的主题键还是从问题解析：改它会影响已存记忆的去重，见 #309。

---

## 2. 目标规划流水线

**主链节点不变，规划节点内部拆成 5 步：**

```text
第 1 步  提取事实  QuestionFacts（代码）
第 2 步  模型规划  Planner（模型提议）
第 3 步  结构校验  Pydantic（代码，已有）
第 4 步  规则裁决  PlanRules（代码）
第 5 步  按需复核  review_plan（模型，受策略控制）
```

### 2.1 第 1 步：提取事实（不调用模型）

```python
@dataclass(frozen=True)
class QuestionFacts:
    periods: tuple[Period, ...]         # 解析出的时间
    period_is_relative: bool            # “本月”“上季度”
    metrics: tuple[str, ...]            # 语义层命中的指标引用
    entities: tuple[EntityMatch, ...]   # 区域、客户、编号（SUP-003）
    wants_document: bool                # “根据资料”“哪些资料支持”
    wants_number: bool                  # “是多少”“统计”
    is_comparison: bool                 # “比较”“环比”
    is_causal: bool                     # “为什么”“原因”
    other_company_mentions: tuple[str, ...]
```

**数据来源：** 时间用规则解析器（复用 `rag/validity.py` 的解析并扩展）；指标和实体来自语义层（见 `10_data_sql.md`）；其余是确定词表。

**作用：** 放进 Planner 上下文作为“代码观察到的事实”，并供第 4 步使用。

### 2.2 第 4 步：规则裁决

规则按固定顺序执行，**每条都有编号和版本，命中就写事件 `plan_rule_applied`**。

| 编号 | 条件 | 动作 |
|---|---|---|
| R1 | 问题提到其他公司或平台内部 | 改为 `refuse` |
| R2 | 明确只要文档，没要数字 | `route=knowledge_only`（现有规则） |
| R3 | 既要文档又要数字 | `route=hybrid`（现有规则） |
| R4 | `route` 含数据 + 指标查询 + 无时间且会话状态也没有 | 改为 `needs_clarification`，缺 `time_range` |
| R5 | 比较问题缺比较期 | 改为反问，缺 `comparison_period` |
| R6 | 问题的指标不在语义层且无相关表 | 改为反问或说明不支持（含广告点击率这类） |
| R7 | `resolved_question` 丢失了问题里的实体或时间 | 退回 Planner 修复一次，再失败就反问 |
| R8 | 存在长期约束，但改写问题没有体现 | 同 R7 |

**规则只收紧，不扩大：** 可以把 `analyze` 改成反问或拒绝，不能把拒绝改成 `analyze`。

**误判风险：** 规则判错会把能答的问题变成反问。所以先走影子模式（只记录，不生效），对比评测后再逐条启用。

### 2.3 第 5 步：按需复核

**先测量，再决定。** 影子阶段继续每次复核，统计复核改变计划的比例和正确性：

| 结果 | 决定 |
|---|---|
| 复核经常纠正错误 | 保持每次复核 |
| 只在某类问题有用 | 只对 `hybrid`、因果问题、规则有冲突时复核 |
| 几乎不改变结果 | 关闭或只在高风险时触发 |

配置 `PLANNER_REVIEW_POLICY=always/conditional`。**这改变主链行为，需要批准。**

### 2.4 计划结构升级

```json
{
  "schema": "plan/2",
  "action": "analyze",
  "route": "data_only",
  "resolved_question": "华东区 2025 年 8 月已交付订单销售额是多少？",
  "intent": {"kind": "business_metric", "required_capabilities": ["销售额"]},
  "scope": {
    "entities": [{"type": "region", "value": "华东区"}],
    "periods": [{"start": "2025-08-01", "end": "2025-08-31", "raw": "2025 年 8 月"}]
  },
  "metric_refs": ["revenue/v1"],
  "applied_rules": []
}
```

`evaluation_scope` 保留一个版本用于兼容。**时间必须是代码解析或校验过的日期，** 模型写的时间与代码解析结果冲突时，以代码为准并写事件。

---

## 3. 技术故障和用户问题分开

现在复核失败时，用户可能被要求“补充指标、时间”，其实是系统故障（`nodes.py:273`、`:322`）。

| 情况 | 新终态 | 用户看到 | 是否可重试 |
|---|---|---|---|
| 确实缺信息 | `needs_clarification` | 具体问题 | |
| 模型临时不可用 | `failed`（`service_unavailable`） | “服务暂时不可用，请稍后重试” | 是 |
| 输出反复不合规 | `failed`（`planning_failed`） | “这个问题暂时处理不了，已记录” | 是 |
| 意图字段缺失 | 退回修复，再失败同上 | 同上 | 是 |

反问率因此可能下降，这是预期结果。评测要把“错误反问”单独计数。

---

## 4. 路由改成决策表（B2）

**把 `router.py` 的条件分支改成表，** 便于穷尽测试：

```python
ROUTING_TABLE: tuple[Rule, ...] = (
    Rule("citation_invalid", when=validation_failed("citations"), then="stop"),
    Rule("number_or_schema_invalid", when=validation_failed("numbers", "schema"),
         then="replan"),
    Rule("cancelled", when=any_outcome("cancelled"), then="stop"),
    Rule("denied", when=any_outcome("denied"), then="stop"),
    Rule("no_records", when=any_outcome("no_matching_records"), then="stop"),
    ...
)
```

| 要求 | 做法 |
|---|---|
| 行为不变 | 先生成全部状态组合，比对旧 `choose_next_action` 和新表的结果（差异为 0） |
| 重试有界 | 每个目标单独计数（`retry_data`、`retry_knowledge`、`replan` 都有上限），超限统一 `stop` |
| 同样的失败不再重跑（已实现，W4-2） | `failure_fingerprint` 记下这一轮为什么失败、失败在什么上；重跑一次后又是同一个指纹就停，原因码 `repeated_failure`。换了 SQL、报错或校验结果的，照旧用到次数上限。数据节点内部同理（#318）：改写后又写出一字不差的同一条 SQL，而上次是校验不过、分组写错或缺约定的列，执行前的检查照做，但不再执行，沿用上次的结果；超时、连接故障和可能随数据变化的数据库报错仍再执行 |
| 删除旧分支 | `router.py:112-168` 只在兼容旧检查点时需要；确认无进行中的旧任务后再删 |
| 可解释 | 每次决策写规则编号和原因 |

---

## 5. 节点结构（B1）

**只移动，不改行为。** 每次一个节点、一个提交。

```text
workflow/orchestration/
    graph.py
    router.py
    state.py          TaskScope（冻结）+ Artifacts（产物）
    node_runner.py    统一包装
    nodes/
        planner.py  planner_review.py  terminal.py
        data.py  knowledge.py  reviewer.py  routing.py
```

**统一包装 `run_node`：** 现在每个节点都要自己写 `_set_stage`、异常转换和 `_checkpoint`。统一成：

```text
run_node(name, fn, state)
  1 检查取消
  2 设置阶段
  3 开 span（见观测设计）
  4 执行 fn
  5 校验 NodeOutcome
  6 写检查点
```

**状态拆分：**

| 类型 | 字段举例 | 规则 |
|---|---|---|
| `TaskScope` | `user_id`、`company_id`、`document_ids`、数据源、快照 | 创建后不可变；不从检查点覆盖（`graph.py:65` 已有此原则） |
| `Artifacts` | `plan`、`data_result`、`knowledge_result` | 节点产出，可进检查点 |
| 运行时对象 | `tool_runtime`、回调 | 不进检查点 |

---

## 6. 一次规划的具体过程

| 问题 | 第 1 步事实 | 模型提议 | 规则裁决 | 结果 |
|---|---|---|---|---|
| 华东区销售额是多少？ | 指标 `revenue/v1`；实体华东；无时间 | 可能 `analyze` 或反问 | **R4** | 反问：“要查询哪个时间范围？” |
| 那华北呢？（有状态） | 实体华北；状态有时间和指标 | `analyze`，改写完整 | 通过 | `data_only` |
| 哪些资料支持 SUP-003 批次异常？ | `wants_document`；编号 SUP-003 | 可能 `hybrid` | **R2** | `knowledge_only` |
| 本月广告点击率是多少？ | 时间相对；指标未命中 | 不定 | **R6** | 说明当前没有这个指标 |
| 请给出 8 月销售额，并根据资料说明原因 | 指标 + 文档 + 因果 | `hybrid` | R3 | `hybrid` |
| 查一下 Beta 公司的销售额 | 其他公司 | 不定 | **R1** | 拒绝 |

**这里的 R1 不是安全边界。** 真正的隔离在 SQL 和数据源层，它只是让回答更清楚。

---

## 7. 失败路径

| 场景 | 系统行为 |
|---|---|
| 第 1 步提取出错 | 写事件，事实为空，继续走模型；规则只用已知事实 |
| 模型超时 | 网关处理；最终失败走第 3 节 |
| 规则之间冲突 | 按编号顺序，第一条终止性规则生效；写事件 |
| R7 修复后仍失败 | 反问，不发错误问题到下游 |
| 重规划次数用完 | 按决策表 `stop`，输出已有证据和限制 |
| 崩溃恢复 | 从白名单节点恢复；规则版本来自任务快照。中断的那一步只重跑 1 次，同一步第 2 次中断就停（W4-1）；重跑时，已付费、还没复用的模型答案不在预算预检里再算一遍，新调用仍按真实账目受硬上限约束（#322） |

---

## 8. 配置

| 配置项 | 默认值 |
|---|---|
| `PLAN_RULES_MODE` | `shadow`（`off` / `shadow` / `enforce`） |
| `PLAN_RULES_VERSION` | `1`，写入快照 |
| `PLANNER_REVIEW_POLICY` | `always` |
| `ROUTER_TABLE_ENABLED` | `false`，迁完删除 |
| `MAX_REPLANS` / `MAX_RETRY_DATA` / `MAX_RETRY_KNOWLEDGE` | 现有上限（`router.py:16`）拆开 |

---

## 9. 落地步骤

**验证命令是计划，尚未运行。** 评测脚本的参数开工时确认。

| 工单 | 改动 | 验证 | 回滚 |
|---|---|---|---|
| **B1a 拆节点** | `orchestration/nodes/`，行为不变 | 全量测试和冒烟不变 | revert |
| **B1b `run_node`** | 统一包装 | 取消、检查点、阶段测试通过 | revert |
| **B2a 复核结果落库** | 复核决定写事件（只有决定和字段差异，不写原文） | 能回答“为什么重规划” | 不影响业务 |
| **B2b 技术故障分离**（改用户可见行为） | `nodes.py:273`、`:322` | 注入故障后不再要求用户补信息 | revert |
| **B2c QuestionFacts** | `planner/facts.py`，只放进事件 | 表驱动测试；大量真实问法 | 不影响业务 |
| **B2d 规则影子** | `planner/rules.py`，`shadow` | 跑路由评测，统计每条规则的命中和对错 | `off` |
| **B2e 规则启用**（**需批准**） | 逐条切 `enforce` | 路由评测高于 43/48；错误反问不增加 | 单条关闭 |
| **B2f 结构化时间** | 计划 `plan/2` | 记忆和评估都用同一时间 | 保留旧字段 |
| **B2g 复核策略**（**需批准，改主链行为**） | 按 2.3 决定 | 准确率不降；规划调用减少 | `always` |
| **B2h 路由决策表** | `router.py` | 全组合比对差异 0 | 开关 |

**费用：** 路由评测有录音时可回放；改了规划提示词就要重新录制，要先批准。

---

## 10. 怎么确认它真的生效

| 检查 | 通过标准 |
|---|---|
| 缺时间问题连跑 15 次 | 15 次都反问，且问的是时间 |
| 文档问题连跑 15 次 | 全部 `knowledge_only` |
| 改写题连跑 15 次 | 比当前 3 轮错 2 轮明显改善 |
| 注入模型故障 | 用户看到的是服务提示，不是补信息 |
| 任一任务 | 能查到命中的规则和路由原因 |
| 路由表 | 和旧函数全组合比对差异 0 |
| 规划调用数 | 有基线和变化报告 |

**仍需开工时确认：** `review_plan` 的实际提示词（这轮只读到调用点）；`rag/validity.py` 的时间解析能覆盖多少说法；现有检查点是否还有依赖旧状态字段的任务。
