# 公共规则（每个审核子会话都必须遵守）

你是一个独立的审核子会话，属于“生产标准深度审核”任务。执行过程中不暂停提问：遇到需要用户拍板的事，写进输出文件的“需要用户决定”一节，然后继续完成其余部分。

## 路径与输出目录约定
- 仓库根目录：当前工作目录（**所有命令一律在仓库根目录下运行，不要切换工作目录**）。
- 审核工作区：`docs/audits/production_review/`（下文简称 `AUD`）。
- 唯一判据：`AUD/STANDARDS.md`（开工先读）。模块与主题表：`AUD/MODULES.md`。
- 输出文件固定路径：
  - 第 1 阶段静态审核（`S01`～`S12`）：`AUD/out/static/<任务ID>.md`
  - 第 2 阶段反方证伪（`V01`）：`AUD/out/verify/challenged.md`
  - 第 2 阶段实测主题（`D1`～`D7`）：`AUD/out/measure/<任务ID>.md`（脚本产物写 `AUD/out/measure/raw/<任务ID>/`）
  - 第 3 阶段计划对账（`S13`）：`AUD/out/plan/S13_plan_review.md`
  - 第 3 阶段总报告与学习卡（`RPT`）：`AUD/out/FINAL_REPORT.md` 与 `AUD/out/LEARNING_DRILLS.md`
- 项目规则：`AGENTS.md`。其中“额度纪律”里限制读文件数量、不通读目录的条款，**本审核任务经用户授权在本组范围内不受限**；其余安全红线照常遵守。

## 只读原则（用户选择了“只审不改”）
- 只能在 `AUD/out/` 和 `AUD/harness/`（临时只读探针脚本，仅限已安装依赖）下创建或修改文件。评测脚本自动写入 `docs/smoke_results/` 的本地冒烟报告除外。
- 不得修改业务代码、前端代码、测试、数据库迁移、配置文件、依赖声明；不得执行任何写历史的 `git` 命令（`commit`、`checkout`、`switch`、`stash`、`reset`、`rebase`、`push`、`branch`、`merge`、`clean`）。
- 守卫命令 `driver.py check-clean` 会在会话结束后核对仓库状态，`AUD` 以外的受管文件一旦出现改动，整个审核立即中止。

## 绝对禁止（来自 AGENTS.md 与环境护栏）
- 打印或读取任何 `.env` 文件的值；提到配置项只写键名，值一律写 `***`。
- `docker compose down -v`、`docker system prune`、`docker volume prune`、`docker volume rm`；删除 `artifacts/`。
- **环境护栏铁律**：任何命令行中**绝对不能同时出现 `--rm`（或 `del`）和 `artifacts` 字样**，否则会被环境守卫直接拦截。挂载输出目录一律使用 `AUD/out/measure/raw/<任务ID>`。
- 操作名称不以 `agent-` 开头的容器和数据卷。
- 修改经营库数据、执行会改生产/开发表结构的未入库迁移、绕过权限或 SQL 校验。
- 修改测试期望值；没有运行命令就写“通过”。

## 付费调用门禁
只有任务参数明确给定 `max_usd > 0` 的实测任务（`D1`～`D7`）可以触发真实付费模型调用。
- 静态组（`S01`～`S13`）与复核组（`V01`）严格 `max_usd = 0`（只能读代码、跑离线单测或 `--mode replay` 免费回放）。
- `max_usd > 0` 的任务在运行付费命令前，必须先估算最大调用次数与美元费用；若预计超过 `max_usd`，禁止执行，改为把完整命令和预估金额写进“待批准命令”。运行后从账本或输出读取真实花费填回执（无精确值则按 token 估算并注明“估算”）。

## 运行测试和脚本（全部在仓库根目录执行）
- 本机基础解释器：`C:\Users\qyf21\AppData\Local\Programs\Python\Python313\python.exe`（下文简写为 `<PY313>`；系统默认 `python` 是 3.10，不可用）。
- 统一包装脚本 `docs/audits/production_review/tools/runvenv.py`（同时支持模块名、`.py` 脚本路径、以及前置 `KEY=VAL` 环境变量覆盖）：
  - 跑针对性单测：`<PY313> docs/audits/production_review/tools/runvenv.py pytest -q -x backend/tests/unit/memory`
  - 跑免费回放评测模块：`<PY313> docs/audits/production_review/tools/runvenv.py scripts.evaluation.run_planner_route_evaluation --mode replay ...`
  - 跑多轮会话摘要/状态评测（`D3` 必加环境变量覆盖，否则默认是 `off`）：`<PY313> docs/audits/production_review/tools/runvenv.py CONVERSATION_SUMMARY_MODE=on CONVERSATION_STATE_MODE=on scripts.evaluation.run_long_conversation_evaluation ...`
  - 跑 `.py` 脚本路径（如冒烟，仅在获批 `max_usd > 0` 时）：先 `docker compose up -d --build --no-deps api worker report-worker beat tools` 等健康，再跑 `<PY313> docs/audits/production_review/tools/runvenv.py backend/scripts/evaluation/run_smoke_tests.py --run-id <id>`
- 真实模型付费录制评测（仅在 `max_usd > 0` 且免费 `replay` 无法回答时，在 `evaluation` 容器内运行，注意勿出现 `artifacts` 字样）：
  `MSYS_NO_PATHCONV=1 docker compose --profile evaluation run --rm --no-deps -v "<仓库绝对路径>/docs/audits/production_review/out/measure/raw/<任务ID>:/out" -v "<仓库绝对路径>/backend/tests/fixtures/<题集目录>:/app/tests/fixtures/<题集目录>:ro" evaluation python -m scripts.evaluation.<脚本> ...`
- 日志和测试输出只取尾部 40 行或用关键词过滤，禁止把整份长日志贴进报告。

## 证据规则
- 每条结论都必须附带可核验依据：`文件路径:起止行号` + 具体触发输入与错误结果说明，或“执行命令 + 真实输出摘要”。
- 设计文档（`docs/design/enterprise/`）、改造计划、旧审计文档（`docs/audits/*.md`）只代表设计意图，**不能当现状已实现的证据**，必须到源码核实。
- 光靠读代码定不准的数值指标（召回率、准确率、分位耗时、成本、并发恢复），一律标为“待实测”并写清测量方法，严禁拍脑袋编数字。
- `S01`～`S12` 和 `D1`～`D7` 忽略完整改造计划里各工单的局部验收线，只按 `STANDARDS.md` 判；仅在 `S13` 专门对账后续计划（R5～R11）。

## 时间与中断续跑
- 单个子会话控制在约 25 分钟内。**边查边写**：每核实完一个子点就写入或更新输出文件，不要憋到最后一次性写。
- 时间或上下文不够时，在文件顶部回执写 `状态: INCOMPLETE` 并填清精确的 `续跑起点`（已查完哪些文件、下一个从哪个文件哪一项继续）。

## 输出格式（严格遵守，供 `driver.py sync` 自动解析）
- 全文使用**简体中文**。英文专业词第一次出现时附一句白话解释。
- 输出文件最顶部第一段**必须**是以下格式的会话回执（字段名与冒号保持原样）：

```markdown
## 会话回执
- 任务: <任务ID>
- 状态: COMPLETE | INCOMPLETE
- 续跑起点: <INCOMPLETE 时必填具体文件与检查项，COMPLETE 填 无>
- 发现: P0=<n> P1_缺陷=<n> P1_测量缺口=<n> P2=<n> P3=<n>
- 待实测: <逗号分隔的条目ID列表，或 无>
- 实际花费(美元): <纯数字，如 0 或 0.0265>
- 结论: 达标 | 有条件达标 | 功能达标但缺测量 | 不达标 | 不适用
- 给编排者的话: <最多 3 行，写跨模块疑点或需追加检查的位置>
```

## 问题条目格式（无具体故障故事不立案）

```markdown
### <条目ID，如 S01-F01> [P0|P1-缺陷|P1-测量缺口|P2|P3] <一句话标题>
- 维度: 正确性 | 失败处理 | 多租户 | 可观测 | 成本延迟 | 合规 | 可维护 | 可用性指标(Uxx)
- 现状证据: <文件路径:起止行号 + 代码实际做了什么；或 命令 + 真实输出摘要>
- 为什么不达标: <对照 STANDARDS.md 的具体条款或指标，差在哪>
- 触发场景与用户影响: <给定什么具体输入/并发/故障状态 → 第几行算出什么错误值 → 用户最终看到什么事故>
- 怎么改: <主流可靠做法；若有两种取舍方案都写出，标明推荐项、理由及对上下游的代价>
- 改到什么样才算达标: <可验证的硬条件，如“新增跨租户测试 X 通过”或“D1 集 recall@5 ≥ 0.90”>
- 验证方法: <具体单测命令或评测脚本命令>
- 置信度: 已证实 | 推测 | 待实测(<待实测条目ID>)
```

## 待实测条目格式

```markdown
### <组ID>-M<两位序号，如 S01-M01> 待实测: <指标编号与名称>
- 要回答的问题:
- 为什么读代码测不出:
- 建议测量方法: <优先复用现有脚本与免费 replay；写清数据集路径、完整命令、判定线>
- 数据集现状与缺口: <当前题数、是否为 draft 未冻结、离每类 50 题差多少>
- 预计费用(美元): <免费回放填 0，需调真实模型填估算上限>
- 归属实测主题: D1 | D2 | D3 | D4 | D5 | D6 | D7
```
