# Issue #469 实施方案：登记“采购明细金额”指标

- **对应 Issue**：`#469`（“采购明细金额”没有登记成指标，写对的 SQL 也被拦）
- **风险等级**：高风险（涉及 SQL 指标口径目录与校验入口，按 `AGENTS.md` 先审方案再实现）
- **核心原则**：只做最小指标登记改动，**不放宽任何现有 SQL / 扇出 / 空值 / 时间校验**，不加依赖、不改表结构。

---

## 1. 目标与现状分析

### 1.1 现状与原因
1. `backend/app/modules/analysis/metrics/metric_catalog.py` 目前登记了 20 项指标（`METRIC_DEFINITIONS`），采购相关仅两项：
   - `purchase_order_count/v1`：`COUNT(purchase_orders.id)`，业务时间列 `purchase_orders.order_date`，`status_scope_note="不按状态筛，含全部状态"`。
   - `purchase_order_amount/v1`：`SUM(purchase_orders.total_cost)`，业务时间列 `purchase_orders.order_date`，`rounding_scale=2`，`status_scope_note="不按状态筛，含全部状态"`。
2. 销售侧同时登记了整单口径（`revenue/v1`，`sales_orders.total_amount`）和明细口径（`order_item_amount/v1`，`sales_order_items.line_amount`）；而采购侧**缺少采购明细行金额**（`purchase_order_items.line_cost`）的登记指标。
3. 当问题按产品品类、SKU 等明细维度查采购金额（如 v15 开发题 `n1-agg-05`：“2025年全年各产品品类的采购明细金额分别是多少”）时：
   - 写 `SUM(purchase_order_items.line_cost)` 并声明 `purchase_order_amount/v1`：被 `metric_validation.py` 拒绝（聚合列不是 `purchase_orders.total_cost`）。
   - 写 `metric_definition_ref: null` 或自拟引用：在默认关闭 `METRIC_GATE_RELAXED` 时被拒绝（未声明或未登记指标）。
   - 改写 `SUM(purchase_orders.total_cost)` 并 `JOIN purchase_order_items -> products -> product_categories`：被 `_fan_out_tables` / `rows_kept_once` 拒绝（`purchase_orders -> purchase_order_items` 是一对多扇出，会把整单金额重复计算）。

### 1.2 为什么登记明细指标就能过现有校验且不放宽规则
根据 `backend/scripts/data/generate_business_data.py`：
- `purchase_orders` 表含 `id, order_date, status, total_cost`（演示数据全为 `received`）。
- `purchase_order_items` 表含 `id, purchase_order_id REFERENCES purchase_orders(id), product_id REFERENCES products(id), quantity, unit_cost, line_cost`。

当指标聚合表为 `purchase_order_items`（`SUM(purchase_order_items.line_cost)`）时，查询各品类采购明细金额的 SQL：
`purchase_order_items -> purchase_orders`（经 `purchase_order_id -> id`）、`purchase_order_items -> products`（经 `product_id -> id`）、`products -> product_categories`（经 `category_id -> id`）全部是**子表到父表（多对一）的外键关联**，`rows_kept_once` 可确认每一条明细行不被复制，无需修改或放宽 `metric_validation.py` 的任何校验逻辑。

---

## 2. 改动方案与方案选型

### 2.1 新指标定义（最小配置）
在 `backend/app/modules/analysis/metrics/metric_catalog.py` 的 `METRIC_DEFINITIONS` 中新增：

- `reference`：`purchase_order_item_amount/v1`（对应机器列名 `purchase_order_item_amount`）
- `display_name`：`采购明细金额`
- `unit`：`CNY`
- `source_columns`：`frozenset({"purchase_order_items.line_cost", "purchase_orders.order_date"})`
- `aggregate_source_column`：`purchase_order_items.line_cost`
- `aggregate_function`：`SUM`
- `time_column`：`purchase_orders.order_date`
- `time_semantics`：`business_calendar_date`
- `rounding_scale`：`2`
- `status_scope_note`：`不按状态筛，含全部状态`（与 `purchase_order_amount/v1`、`purchase_order_count/v1` 保持一致）

以下派生模块无需修改，自动生效：
- `semantic_catalog.METRIC_DEFINITIONS`（由 `metric_catalog.METRIC_DEFINITIONS` 单一事实源派生）
- `semantic_catalog.TIME_COLUMNS`（已有 `purchase_orders -> order_date`）
- `schema_selection.TABLE_TERMS`（`purchase_orders`、`purchase_order_items` 均已有关键词 `"采购"`，`products`、`product_categories` 已有 `"品类"`）
- `coverage.py`（`_METRIC_TABLES` 与 `_ASKED_METRIC` 自动按名称长度降序匹配，`"采购明细金额"` 优先于 `"采购金额"` 映射到 `purchase_order_items`）
- `facts.py`（`"采购明细金额"` 以“额”结尾且在 `_DISPLAY_NAMES` 中，机器名 `purchase_order_item_amount` 为小写字母下划线）

### 2.2 提示词可见性与 CI 回放门禁取舍（需审查确认）

CI `behavior-data` 中的 `sql`（`cassettes_v2`，24 题）和 `model_route`（`cassettes_layers_v1`，20 题）会读取包含 `purchase_orders` 和 `purchase_order_items` 的演示库快照并把 `available_metrics(catalog, question)` 写入提示词；若提示词文本发生变化，离线回放会因请求哈希（`request_key`）失配而报错（`routing` 和 `long_conversation` 不传入该目录快照，不受影响）。因此有两种实现取舍：

1. **方案 A（标准常驻登记，`on_request=False`，逻辑最纯）**
   - **做法**：仅在 `METRIC_DEFINITIONS` 新增 `purchase_order_item_amount/v1`，与 `order_item_amount/v1` 完全对称；同步更新 `test_tool_calling_data_agent.py` 中硬编码的指标数断言（`20 -> 21`）并在 `test_registered_metrics.py` 补充回归测试。
   - **优点**：最简单、无额外条件分支；`metric_lookup` 无参列表和未直接写“采购”字样的问题（如“毛利为什么下降”或用近义词提问）都能直接看到该指标。
   - **代价与风险**：会改变 `cassettes_v2`（24 题）和 `cassettes_layers_v1`（20 题）全部提示词，需经主人批准后付费重录（历史参考约 $0.15）；且 `behavior_gate_baseline.json`（2026-12-14）记录显示全量重录 `model_route` 存在随机波动低于 17/20 基线的风险。

2. **方案 B（仅在问题提及采购时在提示词列出，如类似 `open_receivable/v1` 的按需展示条件）**
   - **做法**：在 `METRIC_DEFINITIONS` 登记该指标并设为仅在问题含“采购”时于 `available_metrics(catalog, question)` 列出（或复用/扩展按需展示字段），SQL 校验 `assess_metric_query` 与按名 `metric_lookup` 始终放行该指标。经检索，`sql_results_v1.json` 与 `sql_results_layers_v1.json` 均不包含“采购”字样。
   - **优点**：44 道 CI 回放录音零失配、零付费重录、不触发 `model_route` 全量重录波动风险；本地与 CI 可直接全绿。
   - **代价与反对理由**：引入关键词触发词表（`shortcut`），若用户问“进货金额/供应商采购行成本”但未字面出现“采购”，提示词不会主动列出该指标；如果直接复用 `on_request=True`，`metric_lookup(name=None)` 也不会返回该指标，且需调整 `test_open_receivable.py` 中 `len(METRIC_DEFINITIONS) - 1` 的断言（或新增独立字段，多 1 处小逻辑）。

**当前推荐**：
- 若优先考虑**零回归风险与不新增付费重录**，推荐 **方案 B**（提示词仅对含“采购”的问题列出，后续若统一重录录音时再去掉按需门槛）；
- 若决定**保持指标列表绝对统一且同意付费重录 `cassettes_v2` + `cassettes_layers_v1`**，则采用 **方案 A**。
- 在本次**方案审查阶段**请审查方与主人明确确认采用方案 A 还是方案 B。

### 2.3 计划改动文件清单（实现阶段）
- `backend/app/modules/analysis/metrics/metric_catalog.py`：新增 `purchase_order_item_amount/v1`。
- （若选方案 B）`backend/app/modules/analysis/data/sql_generation.py`（及视实现方式调整 `backend/app/tool_service/lookups.py` 或 `test_open_receivable.py`）：控制非采购问题不把该指标写进提示词。
- `backend/tests/unit/analysis/test_tool_calling_data_agent.py`：更新指标计数断言（`20 -> 21`）。
- `backend/tests/unit/analysis/test_registered_metrics.py`：新增 `purchase_order_item_amount/v1` 回归测试（多表联查按品类聚合通过、扇出关联/错列/`COALESCE(..., 0)` 仍被拦截、上下文预算 `SQL` / `REVIEW_PLAN` / `REVIEW_SQL` 仍在上限内）。

---

## 3. 出错会怎样 & 怎么退回

### 3.1 出错后果
1. **口径误用或重复计算**：若新指标 `source_columns`、`aggregate_source_column` 或 `time_column` 写错（例如错绑 `purchase_orders.total_cost` 或漏掉 `purchase_orders.order_date`），会导致允许错误 SQL 通过校验或误拦正确 SQL；本方案严格绑定 `purchase_order_items.line_cost` 与 `purchase_orders.order_date`，且**不改** `metric_validation.py` 的任何校验规则，不放宽扇出与空值拦截。
2. **上下文超预算**：多 1 条指标契约会增加约数十 token；需用 `test_expanded_metric_catalog_fits_sql_and_review_context_budgets` 验证 `SQL`、`REVIEW_PLAN`、`REVIEW_SQL` 均未超限。
3. **CI 行为门禁失败**：若选方案 A 但未重录 `cassettes_v2` / `cassettes_layers_v1`，`behavior-data` 会因录音缺失直接失败；即使重录，`model_route` 也有波动风险。

### 3.2 退回方式
- 本改动**不涉及数据库表结构迁移、不改写线上数据、不新增第三方依赖**。
- 若发现口径问题、上下文超限或误放行，直接 `git revert <commit>` 回退对应提交即可恢复原样，无数据残留或迁移回滚风险。

---

## 4. 验收标准

1. **单元测试与回归测试**：
   - `assess_metric_query` 对按品类汇总 `SUM(purchase_order_items.line_cost)`（连接 `purchase_orders`、`products`、`product_categories`）返回 `supported`；
   - 对改写聚合、`COALESCE(..., 0)`、缺时间列、引用 `purchase_order_amount/v1` 并连 `purchase_order_items` 扇出等错误 SQL 仍返回 `insufficient`；
   - 上下文预算测试与既有分析/工作流单元测试全部通过。
2. **静态检查**：`ruff check`、`ruff format --check`、`pyright`、`lint_imports.sh`、`check_links.py` 全部通过。
3. **CI 行为门禁**：`behavior-routing`、`behavior-data`（若选方案 B 需零修改录音直接全绿；若选方案 A 需主人批准后重录对应录音并通过门禁）全绿。

---

## 5. 业内做法参考

1. **dbt MetricFlow (`https://github.com/dbt-labs/metricflow`)**
   - 把明细表（如 `order_items`）建为独立粒度的 `semantic_model`，与订单主表分开定义各自粒度的 `simple` 指标；按品类等维度分析时从明细粒度聚合后再沿多对一实体关系关联维度表，避免跨表直接汇总主表字段。
2. **Cube (`https://github.com/cube-js/cube`)**
   - 为事实主表与明细表分别建模 cube，显式声明 `many_to_one` / `has_many` 关系并将明细金额 `measure` 绑定在明细表粒度上，防止在主表粒度上跨一对多关联产生重复计数。
3. **Malloy (`https://github.com/malloydata/malloy`)**
   - 在数据模型中明确区分源（`source`）的粒度与关联方向，避免将一对多关联后的行直接用于父表度量求和。
