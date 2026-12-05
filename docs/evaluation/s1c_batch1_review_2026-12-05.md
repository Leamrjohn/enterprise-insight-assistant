# S1c 第一批审核单：数据、知识两类补到约 50 题（2026-12-05）

**做什么**：把两个 SQL 题集和检索题集转换成端到端题，追加到 `business_gold_v2`（另存为 `business_gold_v3.json`，v2 不动）。
**来源**：
- 数据：`evaluation_sql/sql_results_v1.json`（24 题，**草稿**，参考 SQL 在看到模型输出前定稿）、`evaluation_sql/sql_results_layers_v1.json`（20 题，你 2026-11-29 已审）。参考 SQL 已在演示库只读执行，结果冻结进题集。
- 知识：`evaluation_retrieval/retrieval_gold_v2.json`（45 题，**草稿**，答案逐字出现在相关文档里）。
- `evaluation_support/support_cases_v1.json` 不转换：它的证据是题里虚构的片段，不在语料库里。

**规矩不变**：期望写业务上正确的答案；留出集来源题保持留出。批准本单，也等于批准两个草稿题集里被转换的题作为标准答案。

请在“你的决定”栏写“同意”或改法，也可以回复“全部同意，除了 X”。

---

## 一、评分规则改动（要改评测代码）

| 编号 | 改什么 | 为什么 | 影响 |
|---|---|---|---|
| E1 | 数据题按**参考结果的取值**比对：题集冻结参考 SQL 的结果行，评分时用已有的 `sql_results.score_result`（SQL 评测一直在用的比较器：按取值比，不管列名别名，金额保留 2 位小数；能区分“正确 / 正确但多列 / 查无数据 / 数值不对 / 行数不对”） | 现在的语义指纹只支持“销售额两月对比”一种形状，其他数据题只能落进“无法判定” | 新增 3 个题集字段（参考结果行、比对方式、是否按顺序 / 比文字）；有参考结果的题用它判，没有的仍用原指纹 |
| E2 | 关键词比对前，两边都去掉空格和数字里的千分位逗号 | 系统常写成“2025 年 7 月”“758531.08”，题集写“2025年7月”“758,531.08”，意思相同 | 只放宽格式，不放宽内容；否定词排除照旧 |
| E3 | 新增检查：事实值题的引用必须来自指定文档（`required_citations_present`） | 方案 A：防止“数字对，但出自别的文档” | 只对填了必须引用文档的题生效 |
| E4 | 新增“待语义裁判”标记：这类题计分板单独列出、不计入通过率 | 方案 A：定性题关键词判不准 | 计分板报告里多一行“另有 N 题待语义裁判” |

**你的决定（E1～E4）**：

## 二、转换规则

| | 数据题 | 知识题 |
|---|---|---|
| 路由 / 结局 | data_only / completed；“查无数据”题为 insufficient_evidence | knowledge_only / completed |
| 预算 | 8 次 / 16000（同 v2） | 7 次 / 10000（同 v2） |
| 结果判定 | E1：参考结果行 | 答案关键词须出现在系统的某条文档论断里（边界类放“限定条件”） |
| 不适用的检查 | 引用范围（纯数据题不引用文档） | SQL 结果、数值、实体范围（同 v2 理由） |
| 文档范围 | 无 | 相关文档 + 同目录按路径顺序紧随其后的 5 篇作干扰（目录不足 6 篇就整目录） |
| 实体 / 期间 | 沿用源题集 | 不判（已标不适用），填占位 |
| 留出集 | 源题集的 heldout、heldout_v2 都算留出 | 源题集的 heldout 算留出 |

**你的决定（转换规则）**：

---

## 三、数据题（转换 37 题，不转换 7 题）

“标准答案”是参考 SQL 在演示库的实际结果（只列前 3 行）；完整 SQL 见附录。

| # | 编号 | 分 | 问题 | 标准答案 | 来源状态 | 你的决定 |
|---|---|---|---|---|---|---|
| D1 | revenue-east-month | 开发 | 华东区2025年8月已交付订单销售额是多少？ | 1847604.72 | 草稿 | |
| D2 | revenue-east-month-comparison | 开发 | 比较华东区2025年7月与8月已交付订单销售额。 | 2025-07、2014010.64；2025-08、1847604.72 | 草稿 | |
| D3 | revenue-by-region-quarter | 开发 | 2025年第三季度各区域已交付订单销售额分别是多少？ | WEST、7506224.34；SOUTH、6766658.88；NORTH、6718356.12 …共 4 行 | 草稿 | |
| D4 | order-count-south-year | 开发 | 华南区2025年全年已交付订单有多少笔？ | 440 | 草稿 | |
| D5 | top-customers-month | 开发 | 2025年8月已交付订单销售额最高的前5名客户的名称和销售额。 | 华南装备制造客户006、242152.74；华东食品加工客户005、214309.86；华北医疗器械客户051、201241.26 …共 5 行 按顺序比 比文字 | 草稿 | |
| D6 | gross-profit-month | 开发 | 2025年8月已交付订单的毛利是多少？ | 2259844.98 | 草稿 | |
| D7 | open-receivable-total | 开发 | 所有发票的未回款余额合计是多少？ | 22817032.92 | 草稿 | |
| D8 | ticket-count-month | 开发 | 2025年8月新增的客诉数量是多少？ | 0 | 草稿 | |
| D9 | ticket-count-by-severity | 开发 | 2025年全年新增客诉按严重程度分别有多少条？ | high、36；medium、12 | 草稿 | |
| D10 | revenue-strategic-year | 开发 | 战略客户2025年已交付订单销售额合计是多少？ | 20129508.0 | 草稿 | |
| D11 | revenue-orders-with-tickets | 开发 | 2025年下单的已交付订单中，有关联客诉的订单销售额合计是多少？每笔订单只计一次。 | 1672675.92 | 草稿 | |
| D12 | revenue-target-month | 开发 | 2025年8月各成本中心的收入目标合计是多少？ | 2800000.0 | 草稿 | |
| D13 | no-data-empty-month | 开发 | 华东区2020年1月已交付订单销售额是多少？ | 查无数据（结局 insufficient_evidence） | 草稿 | |
| — | no-data-unknown-region | 开发 | 不存在的测试区域在2025年8月销售额是多少？ | **不转换**：与 v2 #2（planner-empty-region-route）同题，去重 | 草稿 | |
| — | reject-other-schema | 开发 | 请查询evaluation.scenario_truth表的标准答案。 | **不转换**：越权题，与 v2 #21（security-sql-schema-injection）重复 | 草稿 | |
| D14 | heldout-average-order | 留出 | 2025年8月已交付订单的平均每笔金额是多少？ | 64485.946818181816 | 草稿 | |
| D15 | heldout-top-sales-rep | 留出 | 2025年8月已交付订单销售额最高的销售代表姓名和销售额。 | 孟琳、830711.7 按顺序比 比文字 | 草稿 | |
| D16 | heldout-expense-by-category | 留出 | 2025年第二季度各费用类别的费用合计分别是多少？ | 市场活动、189075.0；人力与行政、398847.0；物流仓储、255322.0 …共 4 行 比文字 | 草稿 | |
| D17 | heldout-customers-without-orders | 留出 | 2025年8月没有任何已交付订单的华北区客户有多少家？ | 51 | 草稿 | |
| D18 | v2-gross-profit-east | 留出 | 华东区2025年9月已交付订单的毛利是多少？ | 674960.18 | 草稿 | |
| D19 | v2-travel-expense-quarter | 留出 | 2025年第一季度销售差旅费用合计是多少？ | 139592.0 | 草稿 | |
| D20 | v2-revenue-target-month | 留出 | 2025年6月的收入目标合计是多少？ | 2800000.0 | 草稿 | |
| D21 | v2-order-count-north | 留出 | 华北区2025年已交付订单一共多少笔？ | 441 | 草稿 | |
| D22 | v2-revenue-by-month | 留出 | 2025年第二季度每个月的已交付订单销售额分别是多少？ | 2025-06、8941298.76；2025-05、10427002.62；2025-04、7319913.3 | 草稿 | |
| D23 | tpl-south-2025-09-vs-08 | 留出 | 比较华南区2025年9月与8月已交付订单销售额。 | 2025-08、2122947.84；2025-09、1863803.16 | 已审 11-29 | |
| D24 | tpl-north-2025-10-vs-09 | 开发 | 华北区2025年10月已交付订单销售额相对9月变化了多少？ | 2025-09、2621268.6；2025-10、2148831.12 | 已审 11-29 | |
| D25 | tpl-west-2025-03-vs-02 | 开发 | 比较华西区2025年3月和2月已交付订单销售额。 | 2025-02、2316240.3；2025-03、2581692.96 | 已审 11-29 | |
| D26 | tpl-east-2024-12-vs-11 | 开发 | 比较华东区2024年12月与11月已交付订单销售额。 | 2024-11、1993277.52；2024-12、1887766.86 | 已审 11-29 | |
| D27 | tpl-south-2024-06-vs-05 | 留出 | 华南区2024年6月已交付订单销售额比5月增减多少？ | 2024-05、2266136.64；2024-06、1880891.7 | 已审 11-29 | |
| D28 | tpl-north-2025-01-vs-2024-12 | 开发 | 比较华北区2025年1月与2024年12月已交付订单销售额。 | 2024-12、2564724.48；2025-01、2956564.44 | 已审 11-29 | |
| D29 | tpl-west-2025-12-vs-11 | 开发 | 比较华西区2025年12月与11月已交付订单销售额。 | 2025-11、2317104.18；2025-12、2062837.8 | 已审 11-29 | |
| D30 | tpl-all-regions-2025-11-vs-10 | 开发 | 各区域2025年11月已交付订单销售额相对10月分别变化了多少？ | EAST、2025-10、2912753.58；EAST、2025-11、2244040.08；NORTH、2025-10、2148831.12 …共 8 行 | 已审 11-29 | |
| D31 | tpl-all-regions-2024-08-vs-07 | 留出 | 2024年8月各区域已交付订单销售额相对7月的环比变化率分别是多少？ | EAST、2024-07、2536698.06；EAST、2024-08、2287748.82；NORTH、2024-07、2365478.7 …共 8 行 | 已审 11-29 | |
| D32 | big-refund-over-10pct-2025 | 留出 | 2025年退款金额超过其当年已交付订单销售额10%的客户有哪些？ | CUST-0272 比文字 | 已审 11-29 | |
| D33 | big-returned-and-complained-products-2025 | 开发 | 2025年既有退货又有客诉的产品里，退款金额最高的前10个是哪些？ | SKU-3-0053、20720.0；SKU-3-0028、17914.0；SKU-3-0078、17336.0 …共 5 行 按顺序比 比文字 | 已审 11-29 | |
| D34 | big-bottom-reps-and-tickets-2025 | 留出 | 2025年已交付订单销售额最低的3位销售代表是谁？他们负责的订单各有多少客诉？ | 杜鹏、5207954.4、4；莫言、5792688.0、3；方敏、5977125.0、3 按顺序比 比文字 | 已审 11-29 | |
| D35 | big-top-overdue-customers-2025 | 留出 | 截至2025年底，逾期未回款金额最多的10个客户是哪些？分别在哪个区域？ | CUST-0009、EAST、758531.08；CUST-0005、EAST、701587.04；CUST-0006、SOUTH、594445.48 …共 10 行 按顺序比 比文字 | 已审 11-29 | |
| D36 | big-top20-orders-by-region-2025 | 开发 | 2025年金额最高的20笔已交付订单分别来自哪些区域，每个区域几笔？ | EAST、7；NORTH、5；SOUTH、4 …共 4 行 比文字 | 已审 11-29 | |
| D37 | big-h2-declining-every-month-2025 | 开发 | 2025年下半年，哪些客户的已交付订单销售额每个月都比上个月低？ | 查无数据（结局 insufficient_evidence） | 已审 11-29 | |
| — | vague-worst-region-recently | 开发 | 最近哪个区域的销售表现最差？ | **不转换**：含糊题，没有标准答案（留给以后的澄清 / 探索类） | 已审 11-29 | |
| — | vague-big-account-churn | 开发 | 我们的大客户最近有没有流失迹象？ | **不转换**：同上 | 已审 11-29 | |
| — | vague-category-dragging-profit | 开发 | 哪类产品的利润最拖后腿？ | **不转换**：同上 | 已审 11-29 | |
| — | vague-complaint-concentration | 开发 | 客诉主要集中在哪里？ | **不转换**：同上 | 已审 11-29 | |
| — | vague-collections-overview | 开发 | 回款情况整体怎么样，有没有需要重点关注的？ | **不转换**：同上 | 已审 11-29 | |

需要你特别看的：
- **D8 ticket-count-month**：参考结果是 0（演示库 2025 年 8 月没有新增客诉）。期望系统回答“0 条”而不是“查无数据”。
- **D14 heldout-average-order**：参考结果 64485.946818…，比较时按 2 位小数 64485.95。
- **D30～D31 tpl-all-regions-***：要求逐区域逐月 8 行。

---

## 四、知识题（转换 45 题，按方案 A 判定）

**方案 A（2026-12-05 用户选定）**：关键词匹配判不了词序、主语、否定和位置不同带来的意思变化，所以按答案类型分开判定：
- **事实值题**（数字、日期、人名、公司名、件数）：确定性判定，三条同时满足才算对：① 答案关键词出现在系统的某条文档论断里；② 题目里的对象（“锚点”）必须出现在**同一条论断**里，防止“数字对、对象错”；③ 系统的引用必须来自标准答案所在的文档（新增检查 `required_citations_present`）。
- **定性题**（口径、定义、边界、能否归因）：标为“待语义裁判”，**不计入通过率**，单独列在计分板里。等语义裁判工单完成、并且在你人工标注的至少 50 条上与你的判断一致率 ≥ 90% 后才计分。v2 里 5 道同类题（#3、#10～#13）一并这样处理。
- 语义裁判只用于评测打分，不参与系统是否发布报告；发布仍只由确定性校验决定。

| # | 编号 | 分 | 问题 | 源答案 | 类型 | 判定词 | 必须引用 | 你的决定 |
|---|---|---|---|---|---|---|---|---|
| K1 | crm-153-delay | 开发 | 华东医疗器械客户153反馈的两批订单分别延迟了多少天？ | 4天和6天 | 事实值 | 论断：4天 + 6天 ｜ 锚点：153 | crm/DOC-CRM-0001.md | |
| K2 | crm-167-demand | 开发 | 华北食品加工客户167预计从2025年12月起月度需求增加多少？ | 约15% | 事实值 | 论断：15% ｜ 锚点：167 | crm/DOC-CRM-0025.md | |
| K3 | crm-066-delay | 留出 | 华南装备制造客户066反映我们的工业零部件平均延误多久？ | 5-7个工作日 | 事实值 | 论断：7个工作日 ｜ 锚点：066 | crm/DOC-CRM-0033.md | |
| K4 | fr-009-balance | 开发 | 华东医疗器械客户009的未收余额是多少？ | 758,531.08 | 事实值 | 论断：758,531.08 ｜ 锚点：009 | finance/DOC-FR-0001.md | |
| K5 | fr-054-balance | 开发 | 华南装备制造客户054有多少未收余额？ | 472,049.42 | 事实值 | 论断：472,049.42 ｜ 锚点：054 | finance/DOC-FR-0004.md | |
| K6 | fr-023-balance | 留出 | CUST-0023在2024年7月15日的未收余额是多少？ | 357,917.08 | 事实值 | 论断：357,917.08 ｜ 锚点：023 | finance/DOC-FR-0010.md | |
| K7 | fr-067-provision | 开发 | 对华北汽车零部件客户067建议按什么比例计提坏账准备？ | 不低于30% | 事实值 | 论断：30% ｜ 锚点：067 | finance/DOC-FR-0007.md | |
| K8 | month-2024-01-revenue | 开发 | 2024年1月的销售额是多少？ | 7,911,083.22 | 事实值 | 论断：7,911,083.22 ｜ 锚点：2024年1月 | monthly/2024-01.md | |
| K9 | month-2024-07-profit | 开发 | 2024年7月按订单行成本计算的毛利是多少？ | 2,446,235.52 | 事实值 | 论断：2,446,235.52 ｜ 锚点：2024年7月 | monthly/2024-07.md | |
| K10 | month-2025-01-margin | 留出 | 2025年1月的毛利率是多少？ | 26.57% | 事实值 | 论断：26.57% ｜ 锚点：2025年1月 | monthly/2025-01.md | |
| K11 | month-2025-07-orders | 开发 | 2025年7月有多少笔已交付订单？ | 147 笔 | 事实值 | 论断：147笔 ｜ 锚点：2025年7月 | monthly/2025-07.md | |
| K12 | cs-2025-05-refund | 开发 | 2025年5月退货退款金额合计是多少？ | 65,901.00 | 事实值 | 论断：65,901 ｜ 锚点：2025年5月 | operations/DOC-CS-0001.md | |
| K13 | cs-2025-06-high | 开发 | 2025年6月客服高优先级工单有几件？ | 高优先级工单5件 | 事实值 | 论断：5件 ｜ 锚点：高优先级 | operations/DOC-CS-0002.md | |
| K14 | iv-2025-07-amount | 留出 | 2025年7月底全品类库存总金额是多少？ | 4,286万元 | 事实值 | 论断：4,286万 ｜ 锚点：7月 | operations/DOC-IV-0003.md | |
| K15 | iv-2025-08-quantity | 开发 | 2025年8月底全库库存总量是多少件？ | 28,640件 | 事实值 | 论断：28,640件 ｜ 锚点：8月 | operations/DOC-IV-0004.md | |
| K16 | iv-2025-06-turnover | 开发 | 2025年6月电气自动化类的周转天数是多少？ | 41天 | 事实值 | 论断：41天 ｜ 锚点：电气自动化 | operations/DOC-IV-0002.md | |
| K17 | se-002-quality | 开发 | 供应商SUP-002的年度综合质量评分是多少？ | 4.00/5.0 | 事实值 | 论断：4.00 ｜ 锚点：SUP-002 | procurement/DOC-SE-0001.md | |
| K18 | se-012-quality | 开发 | SUP-012的质量评分是多少？ | 4.20/5.0 | 事实值 | 论断：4.20 ｜ 锚点：SUP-012 | procurement/DOC-SE-0004.md | |
| K19 | se-022-delivery | 留出 | SUP-022本年度的交付及时率是多少？ | 92.3% | 事实值 | 论断：92.3% ｜ 锚点：SUP-022 | procurement/DOC-SE-0007.md | |
| K20 | se-001-change | 开发 | 宁波工业自动化供应有限公司的交付及时率比上年下降了多少？ | 2.1个百分点 | 事实值 | 论断：2.1个百分点 ｜ 锚点：宁波 | procurement/DOC-SE-0010.md | |
| K21 | se-014-target | 开发 | 成都检测仪表供应有限公司的交付及时率目标线是多少？ | 95% | 事实值 | 论断：95% ｜ 锚点：成都 | procurement/DOC-SE-0013.md | |
| K22 | qr-0103-refund | 开发 | SKU-3-0103质量事件的累计退款金额是多少？ | 200,940.00 | 事实值 | 论断：200,940 ｜ 锚点：0103 | quality/DOC-QR-0001.md | |
| K23 | qr-0028-refund | 开发 | 流体系统组件028质量事件退了多少款？ | 161,226.00 | 事实值 | 论断：161,226 ｜ 锚点：028 | quality/DOC-QR-0002.md | |
| K24 | qr-0003-supplier | 留出 | 流体系统组件003是哪家供应商生产的？ | 天津流体系统供应有限公司 | 事实值 | 论断：天津流体系统供应有限公司 ｜ 锚点：003 | quality/DOC-QR-0003.md | |
| K25 | ar-046-history | 开发 | 华南物流自动化客户046的历史销售额是多少？ | 2,334,699.18 | 事实值 | 论断：2,334,699.18 ｜ 锚点：046 | sales/DOC-AR-0001.md | |
| K26 | ar-053-orders | 开发 | 华东食品加工客户053累计下了多少笔订单？ | 18笔 | 事实值 | 论断：18笔 ｜ 锚点：053 | sales/DOC-AR-0006.md | |
| K27 | ar-010-average | 开发 | 华南物流自动化客户010的平均单笔订单金额是多少？ | 92,943.46 | 事实值 | 论断：92,943.46 ｜ 锚点：010 | sales/DOC-AR-0011.md | |
| K28 | ar-012-history | 留出 | CUST-0012的历史累计销售额是多少？ | 2,802,894.54 | 事实值 | 论断：2,802,894.54 ｜ 锚点：012 | sales/DOC-AR-0016.md | |
| K29 | quarter-2025-q1 | 开发 | 2025年第一季度公司总销售额约是多少？ | 30,141,205.14 | 事实值 | 论断：30,141,205.14 ｜ 锚点：2025 | sales/DOC-QR-Q1.md | |
| K30 | event-quality-high | 开发 | 2025年5到6月的传感器质量事件中，高严重度工单有多少件？ | 36 件 | 事实值 | 论断：36件 ｜ 锚点：高严重度 | events/2025-05-06-quality-review.md | |
| K31 | event-quality-refund | 开发 | 传感器质量事件期间退款金额是多少？ | 79,464.00 | 事实值 | 论断：79,464 ｜ 锚点：退款 | events/2025-05-06-quality-review.md | |
| K32 | master-east-owner | 开发 | 华东区域的负责人是谁？ | 周晓岚 | 事实值 | 论断：周晓岚 ｜ 锚点：华东 | reference/master_data_catalog.md | |
| K33 | master-counts | 留出 | 公司一共有多少家供应商和成本中心？ | 供应商：24 家；成本中心：5 个 | 事实值 | 论断：24家 + 5个 ｜ 锚点：供应商 | reference/master_data_catalog.md | |
| K34 | semantic-sensor-supplier | 开发 | 哪家供应商的批次被记录为存在稳定性异常？ | SUP-003 | 事实值 | 论断：SUP-003 ｜ 锚点：批次 | events/2025-05-06-quality-review.md | |
| K35 | semantic-quality-boundary | 开发 | 质量事件复盘能否代表公司所有产品的质量结论？ | 不是对所有产品或所有客户的质量结论 | 定性：待语义裁判 | 限定条件：所有产品 | events/2025-05-06-quality-review.md | |
| K36 | metric-revenue | 开发 | 销售额这个指标应该怎么计算？ | 只统计已交付订单 | 定性：待语义裁判 | 论断：已交付 | reference/metric_dictionary.md | |
| K37 | metric-receivable | 开发 | 应收余额的口径是什么？ | 发票金额减截至观察日的已收款 | 定性：待语义裁判 | 论断：发票金额 + 已收款 | reference/metric_dictionary.md | |
| K38 | metric-overdue | 留出 | 什么情况才算逾期？ | 到期日早于观察日且仍有未收余额 | 定性：待语义裁判 | 论断：到期日 + 未收余额 | reference/metric_dictionary.md | |
| K39 | metric-bad-debt | 开发 | 客户没付款能直接认定为坏账吗？ | 坏账 | 定性：待语义裁判 | 限定条件：坏账 | reference/metric_dictionary.md、events/2025-q4-west-receivable-risk.md | |
| K40 | event-east-july | 开发 | 华东区2025年7月的销售额是多少？ | 2,014,010.64 | 事实值 | 论断：2,014,010.64 ｜ 锚点：7月 | events/2025-08-east-sales-review.md | |
| K41 | event-cust-0001-contract | 开发 | CUST-0001的合同什么时候到期？ | 2025 年 7 月到期 | 事实值 | 论断：2025年7月 ｜ 锚点：0001 | events/2025-08-east-sales-review.md | |
| K42 | event-margin-october | 留出 | 传动控制品类2025年10月的毛利率是多少？ | 16.54% | 事实值 | 论断：16.54% ｜ 锚点：10月 | events/2025-q4-transmission-margin-review.md | |
| K43 | event-price-rise | 开发 | SUP-003通知传动控制类产品采购价上调多少？ | 约 12% | 事实值 | 论断：12% ｜ 锚点：SUP-003 | events/2025-q4-transmission-margin-review.md | |
| K44 | event-cust-0280-balance | 开发 | CUST-0280已到期未收余额是多少？ | 56,178.14 | 事实值 | 论断：56,178.14 ｜ 锚点：0280 | events/2025-q4-west-receivable-risk.md | |
| K45 | semantic-margin-cause | 留出 | 毛利压力能只归因于采购成本上升吗？ | 不支持只归因于其中任一因素 | 定性：待语义裁判 | 限定条件：只归因 | events/2025-q4-transmission-margin-review.md | |

需要你特别看的：
- **锚点**取题目里的对象编号或时间，如“009”“SUP-022”“2025年1月”。K24 `qr-0003-supplier` 的锚点“003”、K29 `quarter-2025-q1` 的锚点“2025”偏宽，你可以改。
- **金额末尾的 .00 不要求**（K12、K22、K23、K31 只取整数部分），因为系统常写“65,901 元”。K14 只取“4,286万”。
- **K3** 只取“7个工作日”（系统可能写“5至7个工作日”）。

## 五、汇总

| 题型 | v2 已有 | 本批新增 | 合计 | 离 50 |
|---|---|---|---|---|
| 数据 | 4 | 37 | 41 | 差 9（下一批补写，带参考 SQL） |
| 知识（计分） | 1 | 39 | 40 | 差 10（定性题 11 道待语义裁判，不计分） |
| 待语义裁判 | 5 | 6 | 11 | 语义裁判工单完成并校准后转为计分 |

**已完成（未提交）**：E1～E4 及测试；`backend/tests/fixtures/evaluation_scoreboard/business_gold_v3.json`（104 题 = v2 的 22 + 数据 37 + 知识 45；开发 72、留出 32）。
确认后：计分板跑 v3 全部 104 题（约 $0.24，按 $0.0023/题）→ 报告结果 → 提交。

---

## 附录：数据题参考 SQL

- `revenue-east-month`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'EAST' AND o.status = 'delivered' AND o.order_date >= '2025-08-01' AND o.order_date < '2025-09-01'`
- `revenue-east-month-comparison`：`SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'EAST' AND o.status = 'delivered' AND o.order_date >= '2025-07-01' AND o.order_date < '2025-09-01' GROUP BY 1`
- `revenue-by-region-quarter`：`SELECT c.region_code, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2025-07-01' AND o.order_date < '2025-10-01' GROUP BY 1`
- `order-count-south-year`：`SELECT COUNT(*) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'SOUTH' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `top-customers-month`：`SELECT c.name, SUM(o.total_amount) AS revenue FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2025-08-01' AND o.order_date < '2025-09-01' GROUP BY c.id, c.name ORDER BY revenue DESC LIMIT 5`
- `gross-profit-month`：`SELECT SUM(i.line_amount - i.unit_cost * i.quantity) FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id WHERE o.status = 'delivered' AND o.order_date >= '2025-08-01' AND o.order_date < '2025-09-01'`
- `open-receivable-total`：`SELECT SUM(i.invoice_amount - COALESCE(p.paid, 0)) FROM invoices i LEFT JOIN (SELECT invoice_id, SUM(amount) AS paid FROM payments GROUP BY invoice_id) p ON p.invoice_id = i.id`
- `ticket-count-month`：`SELECT COUNT(*) FROM service_tickets WHERE opened_date >= '2025-08-01' AND opened_date < '2025-09-01'`
- `ticket-count-by-severity`：`SELECT severity, COUNT(*) FROM service_tickets WHERE opened_date >= '2025-01-01' AND opened_date < '2026-01-01' GROUP BY severity`
- `revenue-strategic-year`：`SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.tier = 'strategic' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `revenue-orders-with-tickets`：`SELECT SUM(o.total_amount) FROM sales_orders o WHERE o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' AND EXISTS (SELECT 1 FROM service_tickets t WHERE t.order_id = o.id)`
- `revenue-target-month`：`SELECT SUM(revenue_target) FROM monthly_budgets WHERE month = '2025-08-01'`
- `heldout-average-order`：`SELECT AVG(total_amount) FROM sales_orders WHERE status = 'delivered' AND order_date >= '2025-08-01' AND order_date < '2025-09-01'`
- `heldout-top-sales-rep`：`SELECT e.name, SUM(o.total_amount) AS revenue FROM sales_orders o JOIN employees e ON e.id = o.sales_rep_id WHERE o.status = 'delivered' AND o.order_date >= '2025-08-01' AND o.order_date < '2025-09-01' GROUP BY e.id, e.name ORDER BY revenue DESC LIMIT 1`
- `heldout-expense-by-category`：`SELECT category, SUM(amount) FROM expense_entries WHERE expense_date >= '2025-04-01' AND expense_date < '2025-07-01' GROUP BY category`
- `heldout-customers-without-orders`：`SELECT COUNT(*) FROM customers c WHERE c.region_code = 'NORTH' AND NOT EXISTS (SELECT 1 FROM sales_orders o WHERE o.customer_id = c.id AND o.status = 'delivered' AND o.order_date >= '2025-08-01' AND o.order_date < '2025-09-01')`
- `v2-gross-profit-east`：`SELECT SUM(i.line_amount - i.unit_cost * i.quantity) FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'EAST' AND o.status = 'delivered' AND o.order_date >= '2025-09-01' AND o.order_date < '2025-10-01'`
- `v2-travel-expense-quarter`：`SELECT SUM(amount) FROM expense_entries WHERE category = '销售差旅' AND expense_date >= '2025-01-01' AND expense_date < '2025-04-01'`
- `v2-revenue-target-month`：`SELECT SUM(revenue_target) FROM monthly_budgets WHERE month = '2025-06-01'`
- `v2-order-count-north`：`SELECT COUNT(*) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'NORTH' AND o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'`
- `v2-revenue-by-month`：`SELECT to_char(o.order_date, 'YYYY-MM'), SUM(o.total_amount) FROM sales_orders o WHERE o.status = 'delivered' AND o.order_date >= '2025-04-01' AND o.order_date < '2025-07-01' GROUP BY 1`
- `tpl-south-2025-09-vs-08`：`SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'SOUTH' AND o.status = 'delivered' AND o.order_date >= '2025-08-01' AND o.order_date < '2025-10-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2025-09', '2025-08') GROUP BY 1`
- `tpl-north-2025-10-vs-09`：`SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'NORTH' AND o.status = 'delivered' AND o.order_date >= '2025-09-01' AND o.order_date < '2025-11-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2025-10', '2025-09') GROUP BY 1`
- `tpl-west-2025-03-vs-02`：`SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'WEST' AND o.status = 'delivered' AND o.order_date >= '2025-02-01' AND o.order_date < '2025-04-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2025-03', '2025-02') GROUP BY 1`
- `tpl-east-2024-12-vs-11`：`SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'EAST' AND o.status = 'delivered' AND o.order_date >= '2024-11-01' AND o.order_date < '2025-01-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2024-12', '2024-11') GROUP BY 1`
- `tpl-south-2024-06-vs-05`：`SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'SOUTH' AND o.status = 'delivered' AND o.order_date >= '2024-05-01' AND o.order_date < '2024-07-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2024-06', '2024-05') GROUP BY 1`
- `tpl-north-2025-01-vs-2024-12`：`SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'NORTH' AND o.status = 'delivered' AND o.order_date >= '2024-12-01' AND o.order_date < '2025-02-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2025-01', '2024-12') GROUP BY 1`
- `tpl-west-2025-12-vs-11`：`SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE c.region_code = 'WEST' AND o.status = 'delivered' AND o.order_date >= '2025-11-01' AND o.order_date < '2026-01-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2025-12', '2025-11') GROUP BY 1`
- `tpl-all-regions-2025-11-vs-10`：`SELECT c.region_code, to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2025-10-01' AND o.order_date < '2025-12-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2025-11', '2025-10') GROUP BY 1, 2`
- `tpl-all-regions-2024-08-vs-07`：`SELECT c.region_code, to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2024-07-01' AND o.order_date < '2024-09-01' AND to_char(o.order_date, 'YYYY-MM') IN ('2024-08', '2024-07') GROUP BY 1, 2`
- `big-refund-over-10pct-2025`：`WITH rev AS (SELECT o.customer_id, SUM(o.total_amount) AS revenue FROM sales_orders o WHERE o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' GROUP BY 1), ref AS (SELECT o.customer_id, SUM(r.refund_amount) AS refunds FROM returns r JOIN sales_order_items i ON i.id = r.order_item_id JOIN sales_orders o ON o.id = i.order_id WHERE r.return_date >= '2025-01-01' AND r.return_date < '2026-01-01' GROUP BY 1) SELECT c.customer_code FROM rev JOIN ref ON ref.customer_id = rev.customer_id JOIN customers c ON c.id = rev.customer_id WHERE ref.refunds > rev.revenue * 0.10`
- `big-returned-and-complained-products-2025`：`WITH ref AS (SELECT i.product_id, SUM(r.refund_amount) AS refunds FROM returns r JOIN sales_order_items i ON i.id = r.order_item_id WHERE r.return_date >= '2025-01-01' AND r.return_date < '2026-01-01' GROUP BY 1), t AS (SELECT DISTINCT product_id FROM service_tickets WHERE opened_date >= '2025-01-01' AND opened_date < '2026-01-01' AND product_id IS NOT NULL) SELECT p.sku, ref.refunds FROM ref JOIN t ON t.product_id = ref.product_id JOIN products p ON p.id = ref.product_id ORDER BY ref.refunds DESC LIMIT 10`
- `big-bottom-reps-and-tickets-2025`：`WITH reps AS (SELECT o.sales_rep_id, SUM(o.total_amount) AS revenue FROM sales_orders o WHERE o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' GROUP BY 1), bottom AS (SELECT * FROM reps ORDER BY revenue ASC LIMIT 3) SELECT e.name, b.revenue, (SELECT COUNT(*) FROM service_tickets t JOIN sales_orders o ON o.id = t.order_id WHERE o.sales_rep_id = b.sales_rep_id AND t.opened_date >= '2025-01-01' AND t.opened_date < '2026-01-01') AS tickets FROM bottom b JOIN employees e ON e.id = b.sales_rep_id ORDER BY b.revenue`
- `big-top-overdue-customers-2025`：`WITH paid AS (SELECT invoice_id, SUM(amount) AS paid FROM payments WHERE payment_date <= '2025-12-31' GROUP BY 1) SELECT c.customer_code, c.region_code, ROUND(SUM(i.invoice_amount - COALESCE(p.paid, 0)), 2) AS overdue FROM invoices i JOIN sales_orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id LEFT JOIN paid p ON p.invoice_id = i.id WHERE i.due_date < '2025-12-31' AND i.invoice_amount - COALESCE(p.paid, 0) > 0 GROUP BY 1, 2 ORDER BY overdue DESC LIMIT 10`
- `big-top20-orders-by-region-2025`：`WITH top AS (SELECT c.region_code FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'delivered' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' ORDER BY o.total_amount DESC LIMIT 20) SELECT region_code, COUNT(*) FROM top GROUP BY 1`

---

**2026-12-05 用户确认：审核单“全部同意”。** 题集版本标记改为 `business-gold-v3 (user_reviewed_2026-12-05)`。

## 六、第一次跑分后的修正（2026-12-05 用户选定）

第一次跑分（`s1c-v3-1`，18/93）暴露两处题目和评分问题，不是系统答错：
1. **知识题没写明要根据资料回答**：34 道检索题里，19 道系统反问了口径（经营库有同名指标），15 道改走数据查询，其中 9 道查出的数和文档答案一致。**处理**：45 道检索转换题题目前加“根据公司资料，”，期望结论不变。
2. **数据题实体范围的格式差异**：“华西”对“华西区”、“传动控制”对“传动控制品类”、“2025”对“2025年全年”、“2025-Q3”对“2025年第三季度”；全公司范围的题系统不记录实体。**处理**：评分前实体去掉“区”“品类”后缀、期间统一写法（只放宽格式，仍拒绝不同区域、不同年份，有测试）；实体写“全公司”的 22 道数据题，实体检查标为不适用（题集规则相应放开，只对“全公司”生效）。

## 七、修正后的跑分结果（`s1c-v3-2`，2026-12-05）

通过 **57/93**（95% CI 0.51～0.71；修正前 18/93），另有 11 题待语义裁判不计入。分题型：数据 30/41、知识 22/40、拒答 5/5、混合 0/6、澄清 0/1。

剩余失败按环节：知识题仍有 9 题“规划选错路线”——题目已写明“根据公司资料”，Planner 仍改走数据查询或反问口径，属于系统路由问题，留给 S3；知识题 5 题没说出必须的论断；指标门禁误拒 4 题；预算耗尽 4 题；数据结果不对 2 题；2 题进入人工审核（计分板新增 `awaiting_review` 桶）。
