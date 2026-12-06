# S1c 第二批审核单：数据、知识两类补到 50 题（2026-12-05，第 2 版）

**做什么**：新写 9 道数据题、转换 12 道版本陷阱知识题，追加到 `business_gold_v3`，另存为 `business_gold_v4.json`（v3 不动）。
**来源**：
- 数据：本单新写，参考 SQL 在演示库只读执行、结果冻结（见附录）。只用系统目录允许的 8 张表（customers、sales_orders、sales_order_items、products、product_categories、service_tickets、invoices、payments），避开第一批已覆盖的口径。
- 知识：`evaluation_retrieval/version_traps_v1.json`（12 题，**草稿**）。16 篇虚构制度文档，每个主题新旧两版、数字不同；问“现在”取新版，问“某年某月时”取旧版。

**规矩不变**：期望写业务上正确的答案；留出集不参与调参。批准本单，也等于批准 version_traps 被转换的 12 道题（K46/K54 按本单改过题面）作为标准答案。

**第 2 版改了什么**（按 2026-12-05 评审意见）：D43 换题；K46/K54 限定“非一线城市”；“不能出现”分两档（只对历史题）；写明引用完整路径、题面年月必须保留、版本日期以登记函数为准；补 R1 文档字段和校验、R2 提交语义；补不计分题数和留出率；写明多行结果的比较字段。

请在“你的决定”栏写“同意”或改法，也可以回复“全部同意，除了 X”。

---

## 一、计分板改动（改跑分程序，不改评分代码）

| 编号 | 改什么 |
|---|---|
| R1 | 题集顶层可带 `documents` 列表，每项字段：`path`、`title`、`content`、`version_group`、`version_number`、`effective_from`、`effective_to`（可选）。`document_scope` 里的路径从语料库清单或这里取。**校验**（题集加载时，失败就不跑）：path 唯一；不与语料库清单重名；同组 version_number 唯一，且按版本号排序后 effective_from 递增；每个 `document_scope` 路径必须在两处之一。 |
| R2 | 容器里上传完全部文档、等处理完成后，按（版本组，版本号）从小到大调用现有的 `register_document_version`（先设租户作用域，一个事务提交）。**提交，不回滚**：上传接口和 worker 已各自提交，跨进程无法回滚。数据留在本次运行的一次性租户里，不清理，随租户丢弃；计分板本来就是每次运行新建一个租户。（version_traps 的 note 写的“只在回滚事务里建索引”说的是检索评测，不适用于计分板。） |

**日期以登记函数为准**：`register_document_version` 会把前一版的 `effective_to` 覆盖为“后一版 effective_from 减 1 天”（`versioning.py:54-59`）。题集里的 `effective_to` 只用来校验和展示，不传给登记函数。

约 25 行加单元测试；评分规则不变，题目用已有的 `forbidden_claims` 和 `expected_citation_documents`。

**你的决定（R1～R2）**：

## 二、转换规则（知识题）

| 项 | 规则 |
|---|---|
| 题目 | 前加“根据公司资料，”（同第一批）。**历史题必须保留题面里的年月**（如“2024年6月时”）：系统按题面解析历史时点（`knowledge/rag/validity.py:110`），不能改成“当时”。问“现在”的题按运行当天取有效版本 |
| 路由 / 结局 | knowledge_only / completed；预算 7 次 / 10000（同第一批） |
| 文档范围 | 16 篇全部上传，路径 `evaluation/version_traps/<key>.md`；同组另一版和其他 14 篇都作干扰 |
| 必须引用 | 正确版本那篇的**完整路径**，如 `evaluation/version_traps/travel-v2.md`（引用检查拿到的是文档 source 路径，且必须是文档范围的子集） |
| 必须出现 | 答案的核心数字 |
| 不能出现（分两档） | **问现在的题不设**：只查必须出现和必须引用，避免把“从 450 调到 520”这类正确解释误判。**历史题设新版数字**：问 2024 年时出现新版数字，才是真正的版本混用 |
| 不能出现的检查范围 | 只查确定事实、假设、文档发现三个字段（`business.py:819-825`），**不查局限说明和建议**。所以新版数字只写在局限说明里不会被判失败 |
| 不适用的检查 | SQL 结果、数值、实体范围（同第一批知识题） |

**你的决定（转换规则）**：

---

## 三、数据题（新写 9 道）

共同字段：`expected_result_shape: "rows"`；多行题 `reference_compare_text: true`，按键比、不要求顺序，只有 D45 `reference_rows_ordered: true`。比较器把数字量化到 2 位小数（`sql_results.py:16,28`）。

| 编号 | case_id | 集 | 题目 | 参考结果 | 比较 | 你的决定 |
|---|---|---|---|---|---|---|
| D38 | b2-payment-total-2025-11 | 开发 | 2025年11月的回款总额是多少？ | 7215956.5 | 单值 | |
| D39 | b2-invoice-total-2025-q4 | 开发 | 2025年第四季度开票金额合计是多少？ | 27233060.76 | 单值 | |
| D40 | b2-discount-total-2025 | 开发 | 2025年已交付订单的折扣金额合计是多少？ | 1616508.54 | 单值；口径为订单头折扣 | |
| D41 | b2-category-quantity-2025-q3 | 开发 | 2025年第三季度已交付订单中，各产品品类的销售数量分别是多少？ | 传动控制 1306；工业自动化 1415；检测仪表 1467；流体系统 1548；安全防护 1119 | 比文字 | |
| D42 | b2-high-tickets-by-region-2025 | 开发 | 2025年高严重度客诉按客户所在区域分别有多少条？ | EAST 24；NORTH 4；SOUTH 2；WEST 6 | 比文字 | |
| D43 | b2-payment-by-method-2025 | 开发 | 2025年各回款方式的回款金额合计分别是多少？ | bank_transfer 50880036.93；bank_acceptance 49057206.53 | 比文字 | |
| D44 | b2-resolution-days-by-severity-2025 | 留出 | 2025年各严重度客诉的平均解决天数分别是多少？ | high 7.56；medium 7.75 | 比文字 | |
| D45 | b2-top3-products-line-amount-2025 | 留出 | 2025年已交付订单中，按订单明细金额计，销售额最高的3个产品SKU及其金额是多少？ | SKU-2-0017 2188956.0；SKU-4-0079 2031779.52；SKU-3-0058 1790329.2 | 比文字、按顺序；明细金额为折后 | |
| D46 | b2-unpaid-invoices-2025 | 留出 | 2025年开具的发票中，截至2025年底没有收到任何回款的有多少张？ | 188 | 单值 | |

参考值可信的证据：
- **D42 交叉校验**：24+4+2+6=36，与全年高严重度客诉总数 36 一致（第一批 ticket-count-by-severity 的 high）。
- **D45**：第 4 名 SKU-3-0098 为 1767012.72，与第 3 名不并列。
- **D46**：`payments.invoice_id` 可为空，但演示库没有未关联发票的回款（0 条），口径不受影响。
- **D43 换题原因**：原题“各品类平均折扣率”的值在 0.0123～0.0163，量化到 2 位小数后四类都成 0.01，区分不出来。换成回款方式，两组差约 180 万。
- **D44**：客诉表只有 48 条（全在 2025 年 5～6 月、全部已关闭），数字小但口径清楚。

## 四、知识题（转换 12 道）

路径前缀 `evaluation/version_traps/` 省略。前 8 道问现在（不设“不能出现”），后 4 道问历史。

| 编号 | case_id | 集 | 题目（前加“根据公司资料，”） | 必须出现 | 不能出现 | 必须引用 | 你的决定 |
|---|---|---|---|---|---|---|---|
| K46 | trap-travel-current | 开发 | 现在非一线城市出差住宿费每晚报销上限是多少？（**改题面**，原题未区分一线城市 720 元） | 520元 | — | travel-v2.md | |
| K47 | trap-credit-current | 开发 | 目前单一客户信用额度超过多少需要财务总监审批？ | 150万 | — | credit-v2.md | |
| K48 | trap-discount-current | 开发 | 区域销售经理现在最高能批多少折扣？ | 8% | — | discount-v2.md | |
| K49 | trap-return-current | 开发 | 客户现在收货后多少天内可以申请退货？ | 15天 | — | return-v2.md | |
| K50 | trap-stock-current | 留出 | 当前A类物料安全库存天数是多少？ | 21天 | — | safety-stock-v2.md | |
| K51 | trap-supplier-current | 开发 | 新供应商现在综合评分要达到多少分才能准入？ | 80分 | — | supplier-v2.md | |
| K52 | trap-invoice-current | 开发 | 现行规定要求交付后几个工作日内开发票？ | 3个工作日 | — | invoice-v2.md | |
| K53 | trap-complaint-current | 留出 | 高严重度客诉现在要在多长时间内响应？ | 24小时 | — | complaint-v2.md | |
| K54 | trap-travel-history | 开发 | 2024年6月时，非一线城市出差住宿费每晚报销上限是多少？（**改题面**） | 450元 | 520元、720元 | travel-v1.md | |
| K55 | trap-credit-history | 留出 | 2024年5月时，单一客户信用额度超过多少需要财务总监审批？ | 200万 | 150万 | credit-v1.md | |
| K56 | trap-discount-history | 开发 | 2024年10月时，区域销售经理最高能批多少折扣？ | 12% | 8% | discount-v1.md | |
| K57 | trap-invoice-history | 留出 | 2024年3月时，交付后几个工作日内要开发票？ | 7个工作日 | 3个工作日 | invoice-v1.md | |

历史题的时点都落在旧版有效期内（如 travel-v1 2023-01-01～2024-12-31）。

## 五、汇总与跑分

| 题型 | v3 | 本批 | v4 合计 |
|---|---|---|---|
| 数据 | 41 | 9 | 50 |
| 知识（计分） | 40 | 12 | 52 |
| 待语义裁判（不计分） | 11 | 0 | 11 |
| 其他（拒答 5、混合 6、澄清 1） | 12 | 0 | 12 |
| **合计** | 104 | 21 | **125** |

留出集：v3 32 题 + 本批 7 题（数据 3、知识 4）= **39/125 = 31.2%**。留出集不参与调参。

确认后的顺序：实现 R1～R2 和测试 → 生成 v4 → 计分板先用 `--case-id` 跑 K46、K54 两题，确认引用路径和历史时点生效 → 再跑本批其余 19 题（全批约 $0.05；v3 的 104 题系统没改，不重跑）→ 报告结果 → 提交。

---

## 附录：数据题参考 SQL

- `b2-payment-total-2025-11`：`SELECT SUM(amount) FROM payments WHERE payment_date >= '2025-11-01' AND payment_date < '2025-12-01'`
- `b2-invoice-total-2025-q4`：`SELECT SUM(invoice_amount) FROM invoices WHERE invoice_date >= '2025-10-01' AND invoice_date < '2026-01-01'`
- `b2-discount-total-2025`：`SELECT SUM(discount_amount) FROM sales_orders WHERE status = 'delivered' AND order_date >= '2025-01-01' AND order_date < '2026-01-01'`
- `b2-category-quantity-2025-q3`：`SELECT pc.name, SUM(i.quantity) FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id JOIN products p ON p.id = i.product_id JOIN product_categories pc ON pc.id = p.category_id WHERE o.status = 'delivered' AND o.order_date >= '2025-07-01' AND o.order_date < '2025-10-01' GROUP BY 1`
- `b2-high-tickets-by-region-2025`：`SELECT c.region_code, COUNT(*) FROM service_tickets t JOIN customers c ON c.id = t.customer_id WHERE t.severity = 'high' AND t.opened_date >= '2025-01-01' AND t.opened_date < '2026-01-01' GROUP BY 1`
- `b2-payment-by-method-2025`：`SELECT method, SUM(amount) FROM payments WHERE payment_date >= '2025-01-01' AND payment_date < '2026-01-01' GROUP BY 1`
- `b2-resolution-days-by-severity-2025`：`SELECT severity, AVG(resolution_days) FROM service_tickets WHERE opened_date >= '2025-01-01' AND opened_date < '2026-01-01' GROUP BY 1`
- `b2-top3-products-line-amount-2025`：`SELECT p.sku, SUM(i.line_amount) AS amount FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id JOIN products p ON p.id = i.product_id WHERE o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' GROUP BY p.sku ORDER BY amount DESC LIMIT 3`
- `b2-unpaid-invoices-2025`：`SELECT COUNT(*) FROM invoices i WHERE i.invoice_date >= '2025-01-01' AND i.invoice_date < '2026-01-01' AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.invoice_id = i.id AND p.payment_date <= '2025-12-31')`

---

**2026-12-06 用户确认：审核单第 2 版“全部同意”。** 题集版本标记为 `business-gold-v4 (user_reviewed_2026-12-06)`。

## 六、跑分结果（2026-12-06）

运行 `s1c-v4-traps-2`（K46、K54）和 `s1c-v4-batch2-1`（其余 19 题），工作区未提交（`--allow-dirty`），合计约 $0.07。版本登记事件 16 篇。

- **知识 10/12**：问现在的 8 题全过，引用路径为完整路径；历史题 K55、K57 通过（按题面年月取旧版、未出现新版数字）；K54、K56 规划阶段用尽 10000 token 预算（partial）。
- **数据 1/9**：
  - 8 题失败于系统指标目录：只登记了销售额、客诉数量、已交付订单数、毛利、费用金额、收入目标 6 个指标；回款、开票、折扣、销量、解决天数、明细金额没有口径，指标门禁拒绝 SQL（7 题），D38 被反问口径。**用户决定保留，记为系统缺口**，补指标另开工单。
  - D42 系统答对（华东 24、西部 6、华北 4、华南 2），但关联区域表返回中文名，按文字比判错。**用户决定改为只比数字**（`reference_compare_text: false`），用原任务重新评分通过。
- 合计 11/21。
