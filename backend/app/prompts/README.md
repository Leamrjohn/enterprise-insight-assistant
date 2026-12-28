# 系统提示词（G1 / A1b）

每个系统提示词及系统规则片段一个文件，统一登记在 `manifest.json`：`version`（版本）、`file`、`variables`（模板变量）、`sha256`（去掉末尾换行、统一 LF 后的内容哈希）。代码通过 `app/modules/runtime/prompts.py` 的 `get_prompt_registry()` 读取。

**改提示词的步骤：** 改文件 → 升 `version` → 更新 `sha256`（如需保留回滚目标，将旧文件与哈希登记进同条目的可选 `versions` 字段）→ 跑对应评测（录音会失配，需要批准后重录）。只改文件不改清单，API 和 Worker 启动就会失败。

**版本覆盖与回滚：** 通过单一环境变量 `PROMPT_VERSION_OVERRIDES`（JSON 对象，如 `{"sql.generation_snapshot_system":"1.0.0"}`）实现单条或整套一键回滚；不设额外 profile 文件，也不在 `versions` 中重复登记当前激活版本。启动加载时会校验所有历史版本的 `sha256` 且变量占位符集合必须与当前版本一致。

**模板变量：** `${name}`，字面的美元符号写 `$$`；缺变量或多变量都会报错。

**为什么全量收编（变更说明）：** 原计划曾将 SQL 生成与 Data 工具提示词留在代码中等待后续接管；为保证全链路提示词均受 `manifest.json` 哈希追踪、支持单条/整套版本回滚及运行态一致性探针校验，现已将 SQL、Data、Action Loop、Planner 规则、Knowledge 规则、Semantic Review 规则与离线评测裁判提示词全部收编入本目录。动态表结构、指标契约与开关结果仍由调用方拼装后作为 `${var}` 模板变量注入，与上下文引擎测算兼容。
