# V01 工作笔记（编排会话边查边记，最终并入 challenged.md）

基线 `35a1b4f`。审核期间合入的修复：P0-a `73bdb72`、P0-b `3da3894`、P0-c `828931e`、P0-d `f753a86`+`aa7e9fb`、P0-e `f8b43b7`。

## 已复核

- S04-F01（函数黑名单绕过，P0）：P0-a 改为“sqlglot 不认识的函数默认拒绝”（`backend/app/modules/analysis/data/sql_validator.py:101-117`）。探针 `AUD/harness/v01_sql_probe.py`（25 条）：database_to_xml / schema_to_xml / table_to_xml_and_xmlschema / query_to_xml / xpath / to_regclass / has_table_privilege / version / current_user / inet_server_addr / pg_sleep / row_to_json / json_populate_record / set_config / current_setting 全部 DENY；information_schema、pg_catalog、非目录表子查询 DENY。仍 ALLOW：`SELECT repeat('x', 100000000) FROM sales_orders`（sqlglot 认识的普通函数不受限，可构造超大结果，靠语句超时与结果大小兜底）→ 降为 P2（资源型，非越权）。结论：P0 已修复。
- S04-F03（指标 fan-out 放行，P0）：P0-d 修复后 `backend/tests/fixtures/evaluation_gate/behavior_gate_baseline.json` 记录 model_route 12/20 通过、`released_wrong` 3→2（bottom-reps 已正确；refund 数字正确但输出客户名而非编码；另 1 题仍错数发布）。sql_results 21/24、0 错放。结论：部分修复，`released_wrong=2` 仍满足 P0 定义（错的结果被发布），保留 P0，交 D6 回放确认是哪两题、错在数字还是展示。
- S02-F03 / S05-F03 中“awaiting_review 致消息列表 500”“删除被引用文档 500”两个子项：P0-e 已修（`backend/app/modules/conversations/schemas.py`、`backend/app/modules/documents/api.py`、`repository.py`，含集成测试）。两条的其余子项仍待复核。
- S04-F02（search_path + 平台表 RLS）：P0-b 固定 search_path（含 114 行单测）；P0-c 三张表 ENABLE+FORCE RLS（含 130 行 RLS 集成测试）。待 S10 全表清单确认后定为“已修复”。

- S07-F01（价格表与模型名不匹配，P1-缺陷）：`docker exec agent-worker-1` 读取 `get_settings()`：运行中 `llm_model=deepseek-v4-flash`，价格表唯一条目 `model_name=deepseek-v4-flash`（版本 `deepseek-v4.1-flash-peak-2026-10-10`），当前环境预算有效。代码默认值 `deepseek-chat` 与价格表不符且无启动校验的隐患仍在 → 降为 P2（配置启动校验缺失），S07-M01 关闭。

- S01-F01（30 天 TTL 硬过滤）：代码未变，`backend/app/modules/memory/service.py:246` 检索仍过滤 `expires_at > now`，写入 `:558-560` 按 `MEMORY_TTL_DAYS`（默认 30，`core/config/memory.py:12`）设过期 → 维持 P1-缺陷，D1 实测久远记忆召回。
- 代码变动面：12-02 之后除 P0-a～e 外，`workflow/tasks.py`、planner、memory、knowledge、gateway 均无新提交（`git log`），S01～S05、S07 中未被 P0 提交触及的条目代码证据仍有效，V01 只需做“上游是否已拦截/分层是否混淆”的证伪。

## 待复核（V01 正式阶段）
S01-F01/F02/F03，S02-F01/F02/F04，S03-F01～F04，S04-F04～F06，S05-F01/F02/F04，S07-F01，以及 S06、S08～S12 新报告的全部 P0/P1-缺陷。
