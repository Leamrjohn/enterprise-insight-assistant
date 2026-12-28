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

### 2.2 提示词可见性与 CI 回放门禁取舍（已审定：采用方案 B）

CI `behavior-data` 中的 `sql`（`cassettes_v2`，24 题）和 `model_route`（`cassettes_layers_v1`，20 题）会读取包含 `purchase_orders` 和 `purchase_order_items` 的演示库快照并把 `available_metrics(catalog, question)` 写入提示词；若提示词文本发生变化，离线回放会因请求哈希（`request_key`）失配而报错（`routing` 和 `long_conversation` 不传入该目录快照，不受影响）。经方案审查，**定案采用方案 B（独立提示词触发字段，不复用 `on_request`）**：

- **实现定案**：
  1. 不复用 `on_request=True`，在 `MetricDefinition` 新增默认为空的独立字段 `listed_for: str = ""`；`purchase_order_item_amount/v1` 放在 `shipment_count/v1` 之后、`open_receivable/v1` 之前，并设 `listed_for="采购"`。
  2. 仅在 `sql_generation.available_metrics` 增加一处过滤判断：当 `definition.listed_for` 非空且 `question is not None` 时，仅在 `definition.listed_for in question` 时列出；`question is None` 时全量列出（保持 `metric_contract_lines(None)` 等契约不变）。
  3. 触发词只用 `"采购"`，并在代码旁以 `shortcut:` 注释写明限制（非“采购”字面提问时不主动在提示词列出，后续若全量重录录音可再放开）。
  4. `lookups.py`、`unregistered.py`、`metric_validation.py`、`semantic_catalog.BUSINESS_JOINS` 均不改动；`metric_validation.py` 的 SQL 校验与按名 `metric_lookup` 始终认该指标。
  5. 保持非采购题的提示词逐字不变，使 `cassettes_v2`（24 题）和 `cassettes_layers_v1`（20 题）零失配、零付费重录。
- **放弃的方案 A（常驻提示词，`on_request=False`）**：虽无词表限制，但会改动全部 44 题 CI 回放提示词并触发付费全量重录及 `model_route` 基线波动风险，审查决定不采用。

### 2.3 改动文件清单（定案）
- `backend/app/modules/analysis/metrics/metric_catalog.py`：在 `MetricDefinition` 新增 `listed_for: str = ""`，并在 `shipment_count/v1` 之后、`open_receivable/v1` 之前登记 `purchase_order_item_amount/v1`（`listed_for="采购"`，附 `shortcut` 注释）。
- `backend/app/modules/analysis/data/sql_generation.py`：仅在 `available_metrics(catalog, question)` 增加 `definition.listed_for` 在 `question is not None` 时的过滤条件。
- `backend/tests/unit/analysis/test_open_receivable.py`：在 `test_the_metric_is_listed_only_for_a_current_balance` 中从 `every`（`question=None`）过滤掉按关键词触发的 `purchase_order_item_amount/v1`，与非采购问题下的真实列表对齐。
- `backend/tests/unit/analysis/test_tool_calling_data_agent.py`：更新指标数断言 `20 -> 21`。
- `backend/tests/unit/analysis/test_registered_metrics.py`：在测试目录中补齐 `purchase_order_items` / `purchase_orders` / `products` / `product_categories` / `suppliers` 及外键 `purchase_order_items.purchase_order_id -> purchase_orders.id` 等测试夹具（不改校验代码与 `BUSINESS_JOINS`），覆盖按品类/按供应商通过、各类违规 SQL 拦截、含“采购”才列出、不含时提示词逐字不变、`METRIC_GATE_RELAXED` 下不声明指标仍拒、上下文预算测试。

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
