# S1c 第六批审核单：混合题补到 50（2026-12-06）

计划第 0.1 节 S1 第三步（第六批）。现有混合题 6 道，本批新写 44 道，题集 v8 共 366 题。**第 2 版，用户 2026-12-06 同意。**用户 2026-12-06 选定：**新写为主补到 50**、**数和引用都判**。

## 一、出题和评分规则

| 编号 | 规则 | 理由 |
|---|---|---|
| H1 | 每题 = 一个从经营库查的数 + 一条从一篇公司资料里引的事实（原因、分级、建议、风险等定性内容） | 复盘、CRM、评估等叙述文档里的数字不一定和库对得上；数从库查、定性内容从文档引，两边各判各的 |
| H2 | 数据部分按**参考结果行**比对（第一批 E1 的 `score_result`，按取值比、金额两位小数、不管列名） | 复用已有字段 `expected_reference_rows`，不改评分代码 |
| H3 | 知识部分：必须引用目标文档（`expected_citation_documents`），且支持结论里出现必须词（`expected_document_claim_terms`，否定句不算） | 同第一批知识题 |
| H4 | 路由必须是 hybrid；结局 completed；预算 10 次 / 20000 token（同现有混合题） | |
| H5 | 文档范围 = 目标文档 + 同类 3 篇（按文件名顺序取后 3 篇）作干扰 | 检索要选对文档，不是只有一篇可选 |
| H6 | 实体、期间照常判；问“全公司 / 各区域 / 某月总数”的题不判实体（同第一批全公司数据题） | |
| H7 | 留出集：每类每第 3 题，共 14 题（32%） | 计划要求约 30% |

**不改评分代码、不改跑分程序**；只加题集 `business_gold_v8.json` 和 1 个题集单测。

**需要你特别看的**：
- `h-ev-0280-followup`：问的是全部应收未收余额（库里 97,710.62），资料写的是“已到期未收 56,178.14”，口径不同；回答若只报资料里的数，数据部分会判错。
- `h-se-005-products`：SUP-005 在库里没有采购单，改问“在售产品数”。
- 必须词都在原文里核对过存在；“关键客户 / 战略 / 集中度 / 续约”等较短，若你想更严可以改。

## 二、题目（44 道）

| 编号 | 留出 | 问题 | 参考结果 | 引用文档 | 必须词 |
|---|---|---|---|---|---|
| h-ar-046-tier |  | 客户CUST-0046在2025年已交付订单的销售额是多少？并根据公司资料说明，账户复盘把它定为哪一级客户？ | 1,036,672.56 | `sales/DOC-AR-0001.md` | 关键客户 |
| h-ar-003-tier |  | 客户CUST-0003在2025年已交付订单的销售额是多少？并根据公司资料说明，账户复盘把它定为哪一级客户？ | 1,985,679.24 | `sales/DOC-AR-0002.md` | 战略 |
| h-ar-005-tier | 是 | 客户CUST-0005在2025年已交付订单的销售额是多少？并根据公司资料说明，账户复盘把它定为哪一级客户？ | 1,486,996.92 | `sales/DOC-AR-0012.md` | 战略 |
| h-ar-055-tier |  | 客户CUST-0055在2025年已交付订单的销售额是多少？并根据公司资料说明，账户复盘把它定为哪一级客户？ | 825,048.18 | `sales/DOC-AR-0018.md` | 关键客户 |
| h-ar-013-risk |  | 客户CUST-0013在2025年已交付订单的销售额是多少？并根据公司资料说明，账户复盘指出的主要风险是什么？ | 835,069.74 | `sales/DOC-AR-0004.md` | 集中度 |
| h-ar-001-risk | 是 | 客户CUST-0001在2025年已交付订单的销售额是多少？并根据公司资料说明，账户复盘指出的主要风险是什么？ | 1,255,874.52 | `sales/DOC-AR-0009.md` | 集中度 |
| h-ar-059-risk |  | 客户CUST-0059在2025年已交付订单的销售额是多少？并根据公司资料说明，账户复盘指出的主要风险是什么？ | 954,700.56 | `sales/DOC-AR-0020.md` | 集中度 |
| h-fr-009-action |  | 客户CUST-0009目前的应收未收余额是多少？并根据公司资料说明，财务的应收风险提示建议采取什么措施？ | 758,531.08 | `finance/DOC-FR-0001.md` | 授信 |
| h-fr-054-action | 是 | 客户CUST-0054目前的应收未收余额是多少？并根据公司资料说明，财务的应收风险提示建议采取什么措施？ | 472,049.42 | `finance/DOC-FR-0004.md` | 赊销 |
| h-fr-034-action |  | 客户CUST-0034目前的应收未收余额是多少？并根据公司资料说明，财务的应收风险提示建议采取什么措施？ | 413,794.66 | `finance/DOC-FR-0005.md` | 催款函 |
| h-fr-004-action |  | 客户CUST-0004目前的应收未收余额是多少？并根据公司资料说明，财务的应收风险提示建议采取什么措施？ | 390,308.98 | `finance/DOC-FR-0006.md` | 授信 |
| h-fr-001-action | 是 | 客户CUST-0001目前的应收未收余额是多少？并根据公司资料说明，财务的应收风险提示建议采取什么措施？ | 388,006.60 | `finance/DOC-FR-0008.md` | 还款计划 |
| h-fr-019-action |  | 客户CUST-0019目前的应收未收余额是多少？并根据公司资料说明，财务的应收风险提示建议采取什么措施？ | 365,485.83 | `finance/DOC-FR-0009.md` | 还款承诺 |
| h-fr-033-action |  | 客户CUST-0033目前的应收未收余额是多少？并根据公司资料说明，财务的应收风险提示建议采取什么措施？ | 314,246.42 | `finance/DOC-FR-0015.md` | 预付款 |
| h-se-004-renew | 是 | 供应商SUP-004在2025年有多少笔采购订单、采购金额合计多少？并根据公司资料说明，年度评估给出的续约建议是什么？ | 12、6,007,700.00 | `procurement/DOC-SE-0015.md` | 续约；不能出现：有条件续约 |
| h-se-008-renew |  | 供应商SUP-008在2025年有多少笔采购订单、采购金额合计多少？并根据公司资料说明，年度评估给出的续约建议是什么？ | 12、7,703,500.00 | `procurement/DOC-SE-0005.md` | 续约；不能出现：有条件续约 |
| h-se-012-renew |  | 供应商SUP-012在2025年有多少笔采购订单、采购金额合计多少？并根据公司资料说明，年度评估给出的续约建议是什么？ | 12、6,399,300.00 | `procurement/DOC-SE-0004.md` | 有条件续约 |
| h-se-016-renew | 是 | 供应商SUP-016在2025年有多少笔采购订单、采购金额合计多少？并根据公司资料说明，年度评估给出的续约建议是什么？ | 12、6,266,100.00 | `procurement/DOC-SE-0014.md` | 续约；不能出现：有条件续约 |
| h-se-005-products |  | 供应商SUP-005目前供应多少个在售产品？并根据公司资料说明，年度评估给出的续约建议是什么？ | 5 | `procurement/DOC-SE-0002.md` | 有条件续约 |
| h-qr-0103-cause |  | 产品SKU-3-0103在2025年有多少笔退货、退款金额合计多少？并根据公司资料说明，质量分析报告认为问题的主要原因是什么？ | 8、13,396.00 | `quality/DOC-QR-0001.md` | 密封 |
| h-qr-0003-cause | 是 | 产品SKU-3-0003在2025年有多少笔退货、退款金额合计多少？并根据公司资料说明，质量分析报告认为问题的主要原因是什么？ | 7、11,747.00 | `quality/DOC-QR-0003.md` | 密封 |
| h-qr-0053-cause |  | 产品SKU-3-0053在2025年有多少笔退货、退款金额合计多少？并根据公司资料说明，质量分析报告认为问题的主要原因是什么？ | 6、20,720.00 | `quality/DOC-QR-0004.md` | 密封 |
| h-qr-0078-cause |  | 产品SKU-3-0078在2025年有多少笔退货、退款金额合计多少？并根据公司资料说明，质量分析报告认为问题的主要原因是什么？ | 4、17,336.00 | `quality/DOC-QR-0005.md` | 一致性 |
| h-crm-153-delay | 是 | 客户CUST-0153在2025年已交付订单的销售额是多少？并根据公司资料说明，客户在CRM记录里反馈的两批订单分别延迟了多少天？ | 189,901.80 | `crm/DOC-CRM-0001.md` | 4天 + 6天 |
| h-crm-167-demand |  | 客户CUST-0167在2025年已交付订单的销售额是多少？并根据公司资料说明，CRM记录里客户预计从2025年12月起月度需求增加多少？ | 156,293.28 | `crm/DOC-CRM-0025.md` | 15% |
| h-crm-066-delay |  | 客户CUST-0066在2025年已交付订单的销售额是多少？并根据公司资料说明，CRM记录里客户反映工业零部件平均延误多久？ | 456,037.56 | `crm/DOC-CRM-0033.md` | 7个工作日 |
| h-crm-284-demand | 是 | 客户CUST-0284在2025年已交付订单的销售额是多少？并根据公司资料说明，CRM记录里客户预估本季度需求比上季度增长多少？ | 116,536.86 | `crm/DOC-CRM-0010.md` | 20% |
| h-crm-236-leadtime |  | 客户CUST-0236在2025年已交付订单的销售额是多少？并根据公司资料说明，CRM记录里客户希望把标准交付时间缩短到多少？ | 38,800.08 | `crm/DOC-CRM-0020.md` | 10个工作日 |
| h-crm-104-issue |  | 客户CUST-0104在2025年已交付订单的销售额是多少？并根据公司资料说明，CRM记录里客户上月反馈的产品外观问题处理到了什么程度？ | 103,148.10 | `crm/DOC-CRM-0045.md` | 闭环 |
| h-qq-q1-north | 是 | 2025年第一季度各区域已交付订单销售额分别是多少？并根据公司资料说明，季度复盘说华北区域重点客户出了什么变化？ | WEST、7,417,931.94；SOUTH、7,882,027.32；NORTH、7,978,155.36；EAST、6,863,090.52 | `sales/DOC-QR-Q1.md` | 预算 |
| h-qq-q2-south |  | 2025年第二季度各区域已交付订单销售额分别是多少？并根据公司资料说明，季度复盘提醒华南区域要警惕什么？ | WEST、5,928,201.24；SOUTH、6,920,585.46；NORTH、6,969,411.24；EAST、6,870,016.74 | `sales/DOC-QR-Q2.md` | 应收 |
| h-qq-q3-south |  | 2025年第三季度各区域已交付订单销售额分别是多少？并根据公司资料说明，季度复盘说华南区域9月销售额下降的原因是什么？ | WEST、7,506,224.34；SOUTH、6,766,658.88；NORTH、6,718,356.12；EAST、6,394,275.54 | `sales/DOC-QR-Q3.md` | 延迟交付 |
| h-qq-q4-south | 是 | 2025年第四季度各区域已交付订单销售额分别是多少？并根据公司资料说明，季度复盘说华南区域12月的订单出了什么问题？ | WEST、6,401,088.60；SOUTH、7,268,391.00；EAST、7,164,387.30；NORTH、6,399,193.86 | `sales/DOC-QR-Q4.md` | 2026年1月 |
| h-cs-2025-05-reason |  | 2025年5月共开了多少张服务工单？并根据公司资料说明，客服月度分析认为当月退货的主要原因是什么？ | 24 | `operations/DOC-CS-0001.md` | 规格 |
| h-cs-2025-06-reason |  | 2025年6月共开了多少张服务工单？并根据公司资料说明，客服月度分析认为当月退货的主因是什么？ | 24 | `operations/DOC-CS-0002.md` | 质量问题 |
| h-iv-2025-05-slow | 是 | 2025年5月共发运了多少单？并根据公司资料说明，库存物流简报的滞销预警涉及哪类产品？ | 150 | `operations/DOC-IV-0001.md` | 五金工具 |
| h-iv-2025-06-slow |  | 2025年6月共发运了多少单？并根据公司资料说明，库存物流简报的滞销预警涉及哪类产品？ | 133 | `operations/DOC-IV-0002.md` | 气动元件 |
| h-iv-2025-07-slow |  | 2025年7月共发运了多少单？并根据公司资料说明，库存物流简报的滞销预警涉及哪类产品？ | 147 | `operations/DOC-IV-0003.md` | 变频器 |
| h-ev-margin-cause | 是 | 传动控制品类2025年9月和10月的毛利率（以百分比表示，保留两位小数）分别是多少？并根据公司资料说明，毛利下降有哪些候选原因？ | 2025-09、26.48；2025-10、16.54 | `events/2025-q4-transmission-margin-review.md` | 采购 + 折扣 |
| h-ev-0280-followup |  | 客户CUST-0280目前的应收未收余额是多少？并根据公司资料说明，对这个客户应该怎么跟进？ | 97,710.62 | `events/2025-q4-west-receivable-risk.md` | 催收 |
| h-ev-sup003-batch |  | 2025年5月到6月，SUP-003供应的产品共有多少张服务工单？并根据公司资料说明，质量事件复盘认为问题出在哪里？ | 8 | `events/2025-05-06-quality-review.md` | 批次 |
| h-rs-east-risk | 是 | 华东区2025年上半年已交付订单销售额是多少？并根据公司资料说明，华东区域销售策略备忘录提到的主要风险有哪些？ | 13,733,107.26 | `sales/DOC-RS-EAST.md` | 回款 |
| h-rs-south-chance |  | 华南区2025年上半年已交付订单销售额是多少？并根据公司资料说明，华南区域销售策略备忘录认为下半年的重点增长机会是什么？ | 14,802,612.78 | `sales/DOC-RS-SOUTH.md` | 电子 |
| h-rs-north-chance |  | 华北区2025年上半年已交付订单销售额是多少？并根据公司资料说明，华北区域销售策略备忘录建议重点跟进哪类客户？ | 14,947,566.60 | `sales/DOC-RS-NORTH.md` | 能源 |

## 三、汇总

| 类别 | 题数 |
|---|---|
| 账户复盘 | 7 |
| 应收风险 | 7 |
| 供应商评估 | 5 |
| 质量报告 | 4 |
| CRM 记录 | 6 |
| 季度复盘 | 4 |
| 客服分析 | 2 |
| 库存简报 | 3 |
| 事件复盘 | 3 |
| 区域策略 | 3 |
| **合计** | **44**（加原有 6 道，混合题 50） |

**你的决定（H1～H7 和题目）**：2026-12-06 同意 H1～H7 和其余题目，按以下几点调整后定稿（已做进第 2 版）：
- `h-ev-margin-cause` 题干写明“毛利率（以百分比表示，保留两位小数）”，避免 SQL 返回小数被误判。
- 必须词拆成独立词组（表里用“+”分开，每组各在某一条支持结论里出现即可）：`h-ev-margin-cause` 拆为“采购”+“折扣”，`h-crm-153-delay` 拆为“4天”+“6天”，避免分条回答被误判。
- 题集单测加上：必须词非空、只引用 1 篇文档、结局为 completed；v8 的 `dataset_version` 改为 `user_reviewed_2026-12-06`。
- （可选，已采纳）`h-se-004/008/016-renew` 加 `forbidden_claims: ["有条件续约"]`（三篇原文都不含“有条件”）。

## 附录：参考 SQL

- `h-ar-046-tier`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0046' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-ar-003-tier`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0003' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-ar-005-tier`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0005' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-ar-055-tier`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0055' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-ar-013-risk`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0013' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-ar-001-risk`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0001' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-ar-059-risk`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0059' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-fr-009-action`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id WHERE c.customer_code = 'CUST-0009'`
- `h-fr-054-action`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id WHERE c.customer_code = 'CUST-0054'`
- `h-fr-034-action`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id WHERE c.customer_code = 'CUST-0034'`
- `h-fr-004-action`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id WHERE c.customer_code = 'CUST-0004'`
- `h-fr-001-action`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id WHERE c.customer_code = 'CUST-0001'`
- `h-fr-019-action`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id WHERE c.customer_code = 'CUST-0019'`
- `h-fr-033-action`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id WHERE c.customer_code = 'CUST-0033'`
- `h-se-004-renew`：`SELECT COUNT(*), SUM(po.total_cost) FROM purchase_orders po JOIN suppliers s ON s.id = po.supplier_id WHERE s.supplier_code = 'SUP-004' AND po.order_date >= '2025-01-01' AND po.order_date < '2026-01-01'`
- `h-se-008-renew`：`SELECT COUNT(*), SUM(po.total_cost) FROM purchase_orders po JOIN suppliers s ON s.id = po.supplier_id WHERE s.supplier_code = 'SUP-008' AND po.order_date >= '2025-01-01' AND po.order_date < '2026-01-01'`
- `h-se-012-renew`：`SELECT COUNT(*), SUM(po.total_cost) FROM purchase_orders po JOIN suppliers s ON s.id = po.supplier_id WHERE s.supplier_code = 'SUP-012' AND po.order_date >= '2025-01-01' AND po.order_date < '2026-01-01'`
- `h-se-016-renew`：`SELECT COUNT(*), SUM(po.total_cost) FROM purchase_orders po JOIN suppliers s ON s.id = po.supplier_id WHERE s.supplier_code = 'SUP-016' AND po.order_date >= '2025-01-01' AND po.order_date < '2026-01-01'`
- `h-se-005-products`：`SELECT COUNT(*) FROM products p JOIN suppliers s ON s.id = p.supplier_id WHERE s.supplier_code = 'SUP-005' AND p.active`
- `h-qr-0103-cause`：`SELECT COUNT(*), SUM(r.refund_amount) FROM returns r JOIN sales_order_items i ON i.id = r.order_item_id JOIN products p ON p.id = i.product_id WHERE p.sku = 'SKU-3-0103' AND r.return_date >= '2025-01-01' AND r.return_date < '2026-01-01'`
- `h-qr-0003-cause`：`SELECT COUNT(*), SUM(r.refund_amount) FROM returns r JOIN sales_order_items i ON i.id = r.order_item_id JOIN products p ON p.id = i.product_id WHERE p.sku = 'SKU-3-0003' AND r.return_date >= '2025-01-01' AND r.return_date < '2026-01-01'`
- `h-qr-0053-cause`：`SELECT COUNT(*), SUM(r.refund_amount) FROM returns r JOIN sales_order_items i ON i.id = r.order_item_id JOIN products p ON p.id = i.product_id WHERE p.sku = 'SKU-3-0053' AND r.return_date >= '2025-01-01' AND r.return_date < '2026-01-01'`
- `h-qr-0078-cause`：`SELECT COUNT(*), SUM(r.refund_amount) FROM returns r JOIN sales_order_items i ON i.id = r.order_item_id JOIN products p ON p.id = i.product_id WHERE p.sku = 'SKU-3-0078' AND r.return_date >= '2025-01-01' AND r.return_date < '2026-01-01'`
- `h-crm-153-delay`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0153' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-crm-167-demand`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0167' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-crm-066-delay`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0066' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-crm-284-demand`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0284' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-crm-236-leadtime`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0236' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-crm-104-issue`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.customer_code = 'CUST-0104' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `h-qq-q1-north`：`SELECT c.region_code, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2025-04-01' GROUP BY 1`
- `h-qq-q2-south`：`SELECT c.region_code, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2025-04-01' AND o.order_date < '2025-07-01' GROUP BY 1`
- `h-qq-q3-south`：`SELECT c.region_code, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2025-07-01' AND o.order_date < '2025-10-01' GROUP BY 1`
- `h-qq-q4-south`：`SELECT c.region_code, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2025-10-01' AND o.order_date < '2026-01-01' GROUP BY 1`
- `h-cs-2025-05-reason`：`SELECT COUNT(*) FROM service_tickets WHERE opened_date >= '2025-05-01' AND opened_date < '2025-06-01'`
- `h-cs-2025-06-reason`：`SELECT COUNT(*) FROM service_tickets WHERE opened_date >= '2025-06-01' AND opened_date < '2025-07-01'`
- `h-iv-2025-05-slow`：`SELECT COUNT(*) FROM shipments WHERE shipped_date >= '2025-05-01' AND shipped_date < '2025-06-01'`
- `h-iv-2025-06-slow`：`SELECT COUNT(*) FROM shipments WHERE shipped_date >= '2025-06-01' AND shipped_date < '2025-07-01'`
- `h-iv-2025-07-slow`：`SELECT COUNT(*) FROM shipments WHERE shipped_date >= '2025-07-01' AND shipped_date < '2025-08-01'`
- `h-ev-margin-cause`：`SELECT to_char(o.order_date, 'YYYY-MM'), ROUND(SUM(i.line_amount - i.unit_cost * i.quantity) / SUM(i.line_amount) * 100, 2) FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id JOIN products p ON p.id = i.product_id JOIN product_categories pc ON pc.id = p.category_id WHERE pc.name = '传动控制' AND o.status = 'delivered' AND o.order_date >= '2025-09-01' AND o.order_date < '2025-11-01' GROUP BY 1`
- `h-ev-0280-followup`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id WHERE c.customer_code = 'CUST-0280'`
- `h-ev-sup003-batch`：`SELECT COUNT(*) FROM service_tickets t JOIN products p ON p.id = t.product_id JOIN suppliers s ON s.id = p.supplier_id WHERE s.supplier_code = 'SUP-003' AND t.opened_date >= '2025-05-01' AND t.opened_date < '2025-07-01'`
- `h-rs-east-risk`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'EAST' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2025-07-01'`
- `h-rs-south-chance`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'SOUTH' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2025-07-01'`
- `h-rs-north-chance`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'NORTH' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2025-07-01'`

## 四、第一次跑分结果（`s1c-v8-batch6-1`，2026-12-06）

**0/44**（留出 0/14）。题目和参考结果没有发现问题；失败集中在系统的四处：

| 原因 | 题数 | 证据 |
|---|---|---|
| 规划器把“查一个数 + 引资料”判成只查文档（knowledge_only），不查库 | 23 | 规则层 R3 在其中 16 题给出 analyze/hybrid，但规则处于影子模式，不改计划（`analysis/planner/rules.py`）；另 7 道应收题连 R2 也判成只查文档，因为“应收、余额”不在 `facts.py` 的经营指标词表里 |
| 路由对了，报告含推断，按策略转人工复核，计分板不判 | 12 | `reviews/service.py:24` `requires_human_review`：status completed 且有 hypotheses 就等待复核；账户复盘、CRM、区域策略三类全在这里 |
| 混合流程正好用满单任务 8 次模型调用，再规划一次就预算耗尽 | 3 | 任务 2233、2234：state_extract、planner、semantic_review、data×2、knowledge×2、reviewer 共 8 次，第 9 次是 reviewer 退回后的 planner |
| 语义复核或规划要求澄清 | 5 | needs_clarification，没有计划 |
| 其余 | 1 | `h-crm-153-delay` 数据和必须词都对，结局 partial（预期 completed） |

费用：汇总里没算出（cost 为空），按模型调用量估约 $0.2。
