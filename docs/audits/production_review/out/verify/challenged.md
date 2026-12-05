## 会话回执
- 任务: V01
- 状态: COMPLETE
- 续跑起点: 无
- 发现: P0=2 P1_缺陷=23 P1_测量缺口=15 P2=42 P3=14
- 待实测: S01-M01, S01-M02, S02-M01, S02-M02, S03-M01, S03-M02, S03-M03, S04-M01, S04-M02, S05-M01, S05-M02, S06-M01, S06-M02, S06-M03, S07-M02, S07-M03, S07-M04, S07-M05, S08-M01, S08-M02, S08-M03, S09-M01, S09-M02, S09-M03, S10-M01, S10-M02, S12-M01, S12-M02, V01-A-M01, V01-B-M01, V01-B-M02
- 实际花费(美元): 0
- 结论: 不达标
- 给编排者的话: 1) 两条 P0 维持：S04-F03（指标一对多关联残余放行，探针证实 crm_notes/employees 关联求和仍判 supported）与 S10-F01（admin 可自升 owner，同租户纵向越权）；审核期间修复的 S04-F01、S04-F02 已核实修复。2) 新立两条交界 P1：局限信号无统一降级通道（V01-B-F01）、终态由路由停止原因字符串决定（V01-B-F02），二者是 S09 多条缺陷的共同根因，修复顺序应排在 S09 各条之前。3) D7 会杀 Worker、暂停平台库，必须单独最后跑；其余实测可分组并行。

> 本文件由编排会话合并 A/B/C 三组复核（`out/verify/V01_A.md`、`V01_B.md`、`V01_C.md`）与编排笔记 `v01_notes.md` 而成。逐条的 `文件:行号` 依据见各组文件对应行，本表只给裁定与指向。基线 HEAD `35a1b4f`（含 P0-a～P0-e）。
> 计数口径：P0、P1-缺陷为合并去重后的有效条数；P1-测量缺口按 12 份静态回执原数（15 条，多数指向 U14 同一根因，未再细分去重）；P2、P3 为三组回执与 S11 原回执的累加（含降级而来的条目，近似值）。

## 1. 复核裁定总表

### 1.1 P0

| 原条目 | 裁定 | 依据位置 |
|---|---|---|
| S04-F01 SQL 函数黑名单绕过 | **已修复**（P0-a `73bdb72`）；残余 `repeat()` 超大结果降 P2 | `v01_notes.md`；`harness/v01_sql_probe.py` 25 条，15 种导出/探测函数全 DENY |
| S04-F02 search_path 未固定 + 数据源三表无 RLS | **已修复**（P0-b `3da3894`、P0-c `828931e`） | `V01_B.md` 表第 2 行；运行库三表 `relrowsecurity=t, relforcerowsecurity=t`（`V01_C.md` S10-F02 行） |
| S04-F03 指标一对多关联放行 | **维持 P0（部分修复）** | P0-d 拦住了已登记关联与伪筛选；`harness/v01b_metric_probe.py` 证实未登记进 `BUSINESS_JOINS` 的 crm_notes、employees 等关联求和仍判 `supported`，可变成 ConfirmedFact 并写入记忆。门禁 `released_wrong=2` 经回放定位为展示差异（名称 vs 编码），数字正确 |
| S10-F01 admin 自升 owner | **维持 P0**（同租户纵向越权，不跨租户） | `harness/v01c_owner_probe.py` 实测 `admin 自升 owner → OK` |

### 1.2 P1-缺陷（复核后 23 条有效）

| # | 主条目 | 合并进来的条目 | 裁定 | 依据位置 |
|---|---|---|---|---|
| 1 | S01-F01 记忆 30 天 TTL 硬过滤 | — | 维持 | `v01_notes.md`；`V01_A.md` |
| 2 | S01-F03① 附件任务派生记忆管理员可读 | S01-F03② → S10-F10（P2）；③ 降 P3 | 维持（同公司跨用户，不跨租户） | `V01_A.md` |
| 3 | S02-F01 会话状态与摘要默认 off | — | 维持 | `V01_A.md` |
| 4 | S02-F03 ②③ 截断后约束扫描盲区、草稿进摘要 | ① 已修复（P0-e） | 维持 | `V01_A.md` |
| 5 | S02-F04 证据压缩丢 0 分限定句、复核硬截 | — | 维持 | `V01_A.md` |
| 6 | S03-F01 assumptions 不进检查点与恢复白名单 | — | 维持 | `V01_A.md` |
| 7 | S03-F02 路由准确率 36/43 | — | 维持（免费回放复现，Wilson 95% CI 约 [0.70, 0.92]） | `V01_A.md`；`harness/v01a_route_replay.txt` |
| 8 | S03-F04 路由按节点顺序短路 | S08-F03 | 维持。**统一裁定**：A 组建议以 S08-F03 为主，C 组建议以 S03-F04 为主；取较早编号 S03-F04 为主条目，证据用 S08 探针 `harness/s08_router_probe.py` | `V01_A.md`、`V01_C.md` |
| 9 | S04-F04 指标门禁硬绑演示库 | — | 维持（sql_results 21/24 的 3 题均为正确 SQL 被拒） | `V01_B.md` |
| 10 | S04-F05 坏 SQL 原样重放、客户库无建连超时 | — | 维持 | `V01_B.md` |
| 11 | S04-F06 截断“假空结果”、静默 LIMIT、rows[:5] | — | 维持；修法必须走 V01-B-F01 通道 | `V01_B.md` |
| 12 | S05-F01 中文切块失效、128 token 截断 | — | 维持，置信度降为推测；D5 实测 recall@5 ≥ 0.85 则降 P2 | `V01_B.md` |
| 13 | S05-F02 检索基础设施故障无重试/无降级 | 任务快照子项 → S06-F01（P2） | 维持。**统一裁定**：B 组把快照子项并入 S06-F01，C 组反向；取 S06-F01 为快照问题主条目（工具清单更全，P2），S05-F02 只保留“故障无重试/无降级、错误码断链” | `V01_B.md`、`V01_C.md` |
| 14 | S09-F04 被驳回草稿仍展示 | S12-F01 拒绝子项 | 维持（不升 P0：未发布、不写记忆） | `V01_B.md`、`V01_C.md` |
| 15 | S09-F05 数字池化匹配张冠李戴 | — | 维持 | `V01_B.md` |
| 16 | **V01-B-F01** 局限信号无统一降级通道（新） | S09-F01 | 新立 | `V01_B.md` §2 |
| 17 | **V01-B-F02** 终态由路由停止原因字符串决定（新） | S09-F02 | 新立 | `V01_B.md` §2 |
| 18 | S08-F01 发布分两次提交 | S01-F02 写入部分 | 维持；用户影响修正为“报告可见，但消息气泡永停‘正在分析’、记忆与会话状态丢失” | `V01_C.md` |
| 19 | S08-F04 多层重试无总归属、租约恢复无上限 | — | 维持；触发场景修正（上传入口冻结，改为认领后非模型步骤崩溃/挂起） | `V01_C.md` |
| 20 | S10-F02 13 张业务表无 RLS | S02-F06 RLS 子项 | 维持（无可利用读路径，不升 P0）；修法须先有跨租户读通道（V01-C-F01） | `V01_C.md` |
| 21 | S10-F03 限流只认 X-API-Key、进程内存不回收 | S12 给编排者的话② | 维持 | `V01_C.md` |
| 22 | S10-F04 无按租户累计成本上限 | 关联 S11-M03 | 维持 | `V01_C.md` |
| 23 | S10-F05 运维修数脚本目标库与数据源不绑定 | — | 维持（需人工配错才触发） | `V01_C.md` |

### 1.3 降级与驳回

| 原条目 | 原级别 | 裁定 | 理由摘要 |
|---|---|---|---|
| S01-F02 读取部分 | P1-缺陷 | 降 P2（与 S08-F08 同根） | 辅助能力缺降级，不是单任务指标不达标 |
| S02-F02 四节点默认 shadow | P1-缺陷 | 降 P2（S05-F04 shadow 子项并入） | shadow 发原提示词，必要事实不丢；任务级硬预算一直生效 |
| S03-F03 规划复核故障伪装追问 | P1-缺陷 | 降 P2（S09-F08 并入） | 终态标签错，U1 成败不变；漏填 intent 频率 >1% 则升回 P1（V01-A-M01） |
| S05-F03 文档可见性旁路 | P1-缺陷 | 降 P2（删除 500 已修；删除路径并入 S10-F10） | 停用文档在建单与执行两处被拦，进不了 RAG |
| S05-F04 证据裁剪回写 | P1-缺陷 | 降 P2 | 只有被引用片段进入 Reviewer，不产生错误结论 |
| S07-F01 价格表与模型名 | P1-缺陷 | 降 P2 | 运行环境 `llm_model` 与价格表一致；只剩缺启动校验 |
| S08-F02 旧 Worker 不停 | P1-缺陷 | 降 P2 | 工具服务按 `active_execution_id` 拒绝旧执行，不会重复查经营库 |
| S09-F03 证据复核缺席仍 completed | P1-缺陷 | 降 P2 | 数据阶段 SQL 语义复核关闭即失败，指标校验由代码兜底 |
| S12-F01 校验失败子项 | P1-缺陷 | 降 P2 | Reviewer 已剥离模型推断内容，“已确认事实”由代码从 SQL 生成 |
| 驳回伪问题 | — | 0 条 | S01-F02 的故事描述有误但缺陷成立，按合并处理 |

另：B 组建议把“提示词定界标签未转义”统一为一条 P2（S01-F06、S02-F07、S03-F07、S04-F08③、S05-F07 XML 子项同根），总报告按一条计。

## 2. 跨模块交界新发现

| 编号 | 级别 | 一句话 | 详细 |
|---|---|---|---|
| V01-B-F01 | P1-缺陷 | 数据/知识层的局限信号（疑似数据、截断、复核缺席）没有通往报告状态的统一降级通道：疑似数据进 completed 报告撞契约整单失败，截断信号到不了报告 | `V01_B.md:65` |
| V01-B-F02 | P1-缺陷 | 终态由路由停止原因字符串决定、不看 Reviewer 已产出报告：hybrid 下指标门禁拒绝丢掉已答的文档结论整单 failed，可重试故障耗尽反而 completed | `V01_B.md:82` |
| V01-C-F01 | P2 | 若按 S10-F02 推荐直接给 analysis_tasks 等表开 RLS，worker 认领、发件箱、恢复、指标导出会静默读到 0 行；需先设计跨租户读通道 | `V01_C.md:70` |

交界缝核查无新案的部分：S03↔S06↔S08 状态传递（`V01_A.md` §2，结论并入 S03-F01 证据）；S10 RLS ↔ 各业务路径的 `app.company_id` 设置（`V01_C.md` §1.3：所有运行时连接用 `agent_app`，非表属主、不能 BYPASSRLS，各后台路径都设置了作用域）。

## 3. 去重后的 D1～D7 实测任务单

预算：用户已授权付费实测直至审核结束；按 STATE.json 原定总额 $5 封顶，重新分配为 D1 $0.25、D2 $0.5、D3 $0.5、D4 $0.5、D5 $0.5、D6 $0.25、D7 $2.0，预留 $0.5。
执行顺序：D7 会杀 Worker、暂停平台库，**必须单独最后跑**；D1、D5、D6 共用平台测试库，放在同一会话顺序执行；D2+D3 只用录音回放，可并行；D4 的离线部分可并行，依赖运行数据的部分（U3、U4 运行时统计）放到 D7 里一起算。

| 主题 | 条目 | 方法与命令要点 | 免费？ | 题集缺口 | 预算 |
|---|---|---|---|---|---|
| D1 | S01-M01 U7 recall@5、久远记忆 | `run_memory_evaluation memory_scenarios_v3.json`、`run_memory_selection_benchmark`；口径改为 recall@5；补测“>30 天、之后又写入 >100 条”的情形（可用探针直接构造） | 是 | v3 20 题；久远记忆题 0 | $0 |
| D1 | S01-M02 U8 投毒拦截 | `run_memory_poisoning_evaluation`、`run_memory_flag_evaluation`（无录音，需录制） | 否 | 投毒 5 题、flags 10 题草稿 | $0.05 |
| D2 | S03-M01 U2 路由 | 已回放 36/43；只读复用 `harness/v01a_route_replay.txt`，可加 `--planner tool_loop` 对照 | 是 | 留出集 43 题，范围外 1、越权 0、多轮 0 | $0 |
| D2 | S03-M02 执行层分流 | `run_dispatch_evaluation --mode record --max-cost 0.06` 后 replay | 否 | layers_v1 60 题未冻结 | $0.06 |
| D2 | S07-M04 提示词版本回归 | 按 `prompt_set_version` 分组复用路由回放 | 是 | — | $0 |
| D3 | S02-M01 U6 约束保持 | 默认配置与 `CONVERSATION_SUMMARY_MODE=on CONVERSATION_STATE_MODE=on` 各跑一次 `run_long_conversation_evaluation --mode replay --cassette-dir tests/fixtures/evaluation_context/cassettes_c9e_v1`；回放缺失才录制 | 优先免费 | 51 题草稿，20 轮以上约束题 30 | ≤$0.10 |
| D3 | S02-M02 U5 token 分布 | `measure_context_baseline`；D7 后对比 `model_call_records.prompt_tokens` 与引擎估算 | 是 | — | $0 |
| D4 | S06-M03 共享熔断与传输开销 | 新探针：进程内 MCPServer + 假 BreakerStore，注入抛异常的 doc_read，再换公司调用 | 是 | 无脚本 | $0 |
| D4 | S06-M02 U4 参数合规率 | `run_tool_selection_evaluation --mode replay`；无录音则录制 81 题 | 视录音 | 81 题 | ≤$0.3 |
| D4 | V01-B-M02 数据故障/门禁拒绝的终态分布 | 把 `harness/v01b_seam_probe.py` 组合跑成表格；`run_tool_fault_drill` | 是 | 无 hybrid+门禁拒绝题 | $0 |
| D5 | S05-M01 U9 recall@5 | `run_retrieval_evaluation --policies paragraph_jieba_rrf_rerank_v1 passage_jieba_rrf_rerank_v1`，再加 `--compiled`；补 k=5 | 是 | gold_v2 45、version_traps 12，均草稿 | $0 |
| D5 | S05-M02+S09-M02 引用正确率、无依据断言 | evaluation 容器内 `run_support_evaluation --mode record --max-calls 180 --max-cost 0.12`（挂载 `out/measure/raw/D5`），再 replay | 否 | support 24、unanswerable 10，均草稿 | $0.12～0.45 |
| D5 | S09-M03 数字错位放行率 | 扩展 `report_gate.py` 确定性变体 ≥50，直接调 `validate_numbers` | 是 | — | $0 |
| D6 | S04-M01 U10 | 复跑 sql_results 与 model_route 回放（evaluation 容器挂当前代码只读）+ `measure_schema_selection.py`；把 `released_wrong` 拆成数值错/展示不一致 | 是 | sql_results 24 题草稿，单租户 | $0 |
| D6 | S04-M02 + V01-B-M01 | SQL 探针回归；双 Schema search_path 验证；指标门禁未登记关联对抗集（扩展 `v01b_metric_probe.py`） | 是 | — | $0 |
| D6 | S10-M01 跨租户 | 路由×租户矩阵（集成测试库，两家公司，遍历带 `{id}` 的路由）；S10-F01 回归用例只写探针不改测试 | 是 | 无矩阵 | $0 |
| D7 | S09-M01 U1 端到端 | `run_smoke_tests`（基线约 $0.026）+ evaluation 容器内 `run_business_evaluation --cases tests/fixtures/evaluation/business_gold_v1.json`（30 题）；按 `publication.reason_code` 分桶 | 否 | 30 题，期望 completed 仅 3 | ~$0.15 |
| D7 | S08-M01 + S12-M01 U11 延迟与受理 | 记录 `accept_ms`、`first_progress_ms`、简单/复杂 P95；受理时延可用 replay 网关跑 ≥200 次 | 部分 | 无简单/复杂标签 | ≤$0.5 |
| D7 | S08-M02 U13 恢复 | 恢复演练：各阶段 `docker kill agent-worker-1`、`docker pause agent-platform-postgres`，统计重复发布与恢复时间；含 S08-F01 故障注入 | 否（可 replay 网关降费） | 无脚本 | ≤$0.5 |
| D7 | S08-M03、S10-M02 多租户排队、成本上限、限流 | 两家公司并发、A 压 B；登录暴力、随机 API Key | 是（replay/本地网关） | 无脚本 | $0 |
| D7 | S12-M02 浏览器状态展示 | 驳回草稿、API 重启轮询、快速切会话、S08-F01 状态截图 | 是 | — | ≈$0.01 |
| D7（运行数据） | S06-M01 U3、S07-M02/M03/M05、S03-M03、V01-A-M01 | D7 跑完后只读统计 `tool_call_records`、`model_call_records`、`workflow_events`、`analysis_tasks.result_data` | 是 | 取决于 D7 跑量 | $0 |
