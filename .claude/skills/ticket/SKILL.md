---
name: ticket
description: 按 AGENTS.md 开始一个工单：找到工单行、查前置、写方案并送审，通过后直接开工
disable-model-invocation: true
argument-hint: <工单号，例如 B2i>
---

# 开始工单 $ARGUMENTS

规则以 `AGENTS.md` 为准（本会话已加载就不要重读）。下面只写工单特有的步骤。

## 1. 读工单（只读这些）

1. `docs/plan/complete_plan_2026-11-07.md`：先看第 0 节（优先于后面各段），再用 Grep 找到工单 `$ARGUMENTS` 所在的行和段落，不通读全文。
2. `docs/design/enterprise/` 里对应模块的设计，只读相关段落（用 Grep 定位）。
3. 和这个工单或它的前置有关的 PR 和 Issue（`gh pr list --state all --search`、`gh issue list --search`）；2026-12-23 以前的记录用 Grep 查 `docs/worklog.md`。

找不到这个工单号时，停下来告诉主人。

## 2. 核对能不能开工

- **前置：** 计划里写明的前置工单是否有已合并的 PR，或在 `docs/worklog.md` 里有完成记录。没有就停下说明。
- **工作区：** 按 `AGENTS.md`“工作流程”用独立 worktree，从最新 `origin/main` 开短分支。和本工单无关的未提交改动不要动。

## 3. 方案和审查

- 按 `AGENTS.md`“工作流程”第 1 步写方案（目标、做法、风险、验收标准、业内参考），按“模型分工”送审，打回就改完再审；符合“小改动只审一次”的不单独送审方案。
- 通过后直接开工。哪些事要停下、要问主人，按 `AGENTS.md`“自主权限”整节处理。
- 计划里旧的“分工”“批准”列不是前置条件（见 `AGENTS.md`“角色分工”），除非主人在当次任务里要求。

## 4. 开工

按 `AGENTS.md`“工作流程”：错误先复现，再修改，再验证；本机只跑相关测试。

结束时用 `/wrap-ticket` 收尾。
