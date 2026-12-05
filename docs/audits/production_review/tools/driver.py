"""生产标准深度审核：状态同步、提示词拼装、预算门禁与仓库只读守卫工具。"""

from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

AUD_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = AUD_DIR.parents[2]
STATE_PATH = AUD_DIR / "STATE.json"
MODULES_PATH = AUD_DIR / "MODULES.md"
PROMPTS_DIR = AUD_DIR / "prompts"

STAGE_ORDER = ("static", "verify", "measure", "plan", "report")
STAGE_TEMPLATE = {
    "static": "stage1_static.md",
    "verify": "stage2_verify_and_measure.md",
    "measure": "stage2_verify_and_measure.md",
    "plan": "stage3_plan_and_report.md",
    "report": "stage3_plan_and_report.md",
}
ALLOWED_DIRTY_PREFIXES = (
    "docs/audits/production_review/",
    "docs/smoke_results/",
    "artifacts/",
)
RECEIPT_HEADER = "## 会话回执"
FINDINGS_PATTERN = re.compile(
    r"P0=(\d+)\s+P1_缺陷=(\d+)\s+P1_测量缺口=(\d+)\s+P2=(\d+)\s+P3=(\d+)"
)


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")


def load_state() -> dict[str, Any]:
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def save_state(state: dict[str, Any]) -> None:
    state["updated_at"] = date.today().isoformat()
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def extract_module_section(task_id: str) -> str:
    text = MODULES_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()

    if task_id == "V01":
        start = next(
            (i for i, line in enumerate(lines) if line.startswith("## ") and "V01" in line),
            None,
        )
        if start is None:
            raise ValueError("MODULES.md 中找不到 V01 段落")
        collected = [lines[start]]
        for line in lines[start + 1 :]:
            if line.startswith("## "):
                break
            collected.append(line)
        return "\n".join(collected).strip()

    if re.fullmatch(r"D[1-7]", task_id):
        header_lines = [
            "| ID | 主题 | 对应指标 | 优先用的现有脚本 |",
            "|---|---|---|---|",
        ]
        prefix = f"| {task_id} |"
        matched = [line for line in lines if line.strip().startswith(prefix)]
        if not matched:
            raise ValueError(f"MODULES.md 实测表中找不到 {task_id}")
        return "\n".join([*header_lines, *matched])

    heading_prefix = f"### {task_id} "
    start = next(
        (i for i, line in enumerate(lines) if line.startswith(heading_prefix)),
        None,
    )
    if start is None:
        raise ValueError(f"MODULES.md 中找不到标题 {heading_prefix!r}")
    collected = [lines[start]]
    for line in lines[start + 1 :]:
        if line.startswith(("### ", "## ", "---")):
            break
        collected.append(line)
    return "\n".join(collected).strip()


def parse_receipt(markdown_text: str, expected_task_id: str) -> dict[str, Any]:
    lines = markdown_text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.strip() == RECEIPT_HEADER),
        None,
    )
    if start is None:
        raise ValueError(f"缺少 {RECEIPT_HEADER!r} 标题块")

    fields: dict[str, str] = {}
    for line in lines[start + 1 : start + 15]:
        stripped = line.strip()
        if not stripped:
            if fields:
                break
            continue
        if stripped.startswith("#"):
            break
        if stripped.startswith("- ") and ":" in stripped:
            key, val = stripped[2:].split(":", 1)
            fields[key.strip()] = val.strip()

    actual_task = fields.get("任务")
    if actual_task != expected_task_id:
        raise ValueError(f"回执任务号不匹配: 期望 {expected_task_id}, 实际 {actual_task}")

    raw_status = fields.get("状态", "")
    if raw_status not in {"COMPLETE", "INCOMPLETE"}:
        raise ValueError(f"非法回执状态: {raw_status!r}")

    findings_raw = fields.get("发现", "")
    match = FINDINGS_PATTERN.search(findings_raw)
    if not match:
        raise ValueError(
            f"发现统计格式不合规范（应为 P0=n P1_缺陷=n P1_测量缺口=n P2=n P3=n）: {findings_raw!r}"
        )
    counts = {
        "P0": int(match.group(1)),
        "P1_bug": int(match.group(2)),
        "P1_eval_gap": int(match.group(3)),
        "P2": int(match.group(4)),
        "P3": int(match.group(5)),
    }

    try:
        spent = float(fields.get("实际花费(美元)", "0"))
    except ValueError as exc:
        raise ValueError(f"实际花费必须是纯数字: {fields.get('实际花费(美元)')!r}") from exc

    return {
        "status": "complete" if raw_status == "COMPLETE" else "incomplete",
        "resume_from": fields.get("续跑起点", "无"),
        "findings": counts,
        "pending_measures": fields.get("待实测", "无"),
        "spent_usd": round(spent, 6),
        "conclusion": fields.get("结论", "未填"),
        "note_to_orchestrator": fields.get("给编排者的话", ""),
    }


def compute_current_stage(tasks: dict[str, dict[str, Any]]) -> str:
    for stage in STAGE_ORDER:
        stage_tasks = [t for t in tasks.values() if t["stage"] == stage]
        if any(t["status"] != "complete" for t in stage_tasks):
            return stage
    return "done"


def cmd_sync(_args: argparse.Namespace) -> int:
    state = load_state()
    tasks: dict[str, dict[str, Any]] = state["tasks"]
    errors: list[str] = []
    updated_count = 0

    for task_id, info in tasks.items():
        out_path = REPO_DIR / info["output"]
        if not out_path.exists():
            continue
        try:
            parsed = parse_receipt(out_path.read_text(encoding="utf-8"), task_id)
        except ValueError as exc:
            errors.append(f"{task_id} ({info['output']}): {exc}")
            continue

        max_usd = float(info["max_usd"])
        if parsed["spent_usd"] > max_usd + 1e-6:
            errors.append(
                f"{task_id}: 实际花费 ${parsed['spent_usd']:.4f} 超出预算上限 ${max_usd:.4f}"
            )
        info.update(parsed)
        updated_count += 1

    state["total_spent_usd"] = round(
        sum(float(t.get("spent_usd", 0.0)) for t in tasks.values()),
        6,
    )
    state["current_stage"] = compute_current_stage(tasks)
    save_state(state)

    print(
        f"已同步 {updated_count} 个输出文件 | 当前阶段: {state['current_stage']} | "
        f"累计花费: ${state['total_spent_usd']:.4f} / 批准上限 ${state['total_approved_budget_usd']:.4f}"
    )
    if errors:
        for err in errors:
            sys.stderr.write(f"[回执错误] {err}\n")
        return 1
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    state = load_state()
    tasks: dict[str, dict[str, Any]] = state["tasks"]
    print(
        f"当前阶段: {state['current_stage']} | "
        f"累计花费: ${state['total_spent_usd']:.4f} / ${state['total_approved_budget_usd']:.4f}"
    )
    print("-" * 86)
    print(f"{'ID':<5} {'阶段':<8} {'状态':<11} {'预算/已花($)':<15} {'发现(P0/P1缺/P1测)':<20} 标题")
    print("-" * 86)
    for task_id, info in tasks.items():
        findings = info.get("findings")
        f_str = (
            f"{findings['P0']}/{findings['P1_bug']}/{findings['P1_eval_gap']}"
            if findings
            else "-"
        )
        budget_str = f"{info['max_usd']:.2f}/{info['spent_usd']:.4f}"
        print(
            f"{task_id:<5} {info['stage']:<8} {info['status']:<11} "
            f"{budget_str:<15} {f_str:<20} {info['title']}"
        )
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    state = load_state()
    tasks: dict[str, dict[str, Any]] = state["tasks"]
    stage = compute_current_stage(tasks)
    if stage == "done":
        ready: list[str] = []
    else:
        ready = [
            tid
            for tid, info in tasks.items()
            if info["stage"] == stage and info["status"] != "complete"
        ]
    if args.json:
        print(json.dumps({"stage": stage, "ready_tasks": ready}, ensure_ascii=False))
    else:
        print(f"当前可执行阶段: {stage} | 待跑任务 ({len(ready)}): {', '.join(ready) or '无'}")
    return 0


def build_prompt(task_id: str) -> str:
    state = load_state()
    tasks: dict[str, dict[str, Any]] = state["tasks"]
    if task_id not in tasks:
        raise KeyError(f"未知任务 ID: {task_id}（可选: {', '.join(tasks)}）")

    info = tasks[task_id]
    common_text = (PROMPTS_DIR / "common.md").read_text(encoding="utf-8").strip()
    template_name = STAGE_TEMPLATE[info["stage"]]
    stage_text = (PROMPTS_DIR / template_name).read_text(encoding="utf-8").strip()
    module_section = extract_module_section(task_id)

    resume_val = info.get("resume_from", "无")
    resume_desc = "无（首次运行，从头开始）" if resume_val in {"", "无"} else resume_val

    replacements = {
        "{{TASK_ID}}": task_id,
        "{{OUTPUT_PATH}}": info["output"],
        "{{MAX_USD}}": f"{float(info['max_usd']):.2f}",
        "{{RESUME_FROM}}": resume_desc,
        "{{MODULE_SECTION}}": module_section,
    }
    for placeholder, value in replacements.items():
        stage_text = stage_text.replace(placeholder, value)

    return f"{common_text}\n\n---\n\n{stage_text}\n"


def cmd_prompt(args: argparse.Namespace) -> int:
    prompt_text = build_prompt(args.task_id)
    if args.out:
        out_file = Path(args.out)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(prompt_text, encoding="utf-8")
        print(f"已写入提示词: {out_file} ({len(prompt_text)} 字符)")
    else:
        print(prompt_text)
    return 0


def cmd_set_budget(args: argparse.Namespace) -> int:
    state = load_state()
    tasks: dict[str, dict[str, Any]] = state["tasks"]
    task_id = args.task_id
    if task_id not in tasks:
        sys.stderr.write(f"未知任务 ID: {task_id}\n")
        return 2
    if args.usd < 0:
        sys.stderr.write("预算金额不能为负数\n")
        return 2
    if tasks[task_id]["stage"] != "measure" and args.usd > 0:
        sys.stderr.write(f"拒绝设置: 只有实测阶段 (D1～D7) 才能设置大于 0 的美元预算，{task_id} 属于 {tasks[task_id]['stage']}\n")
        return 2

    tasks[task_id]["max_usd"] = round(args.usd, 4)
    state["total_approved_budget_usd"] = round(
        sum(float(t["max_usd"]) for t in tasks.values()),
        4,
    )
    save_state(state)
    print(
        f"已更新 {task_id} 预算上限为 ${args.usd:.4f} | "
        f"当前批准总预算: ${state['total_approved_budget_usd']:.4f}"
    )
    return 0


def cmd_check_clean(_args: argparse.Namespace) -> int:
    proc = subprocess.run(
        ["git", "status", "--porcelain", "-uall"],
        cwd=REPO_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    violations: list[str] = []
    for raw_line in proc.stdout.splitlines():
        if not raw_line.strip():
            continue
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        normalized = path_part.strip('"').replace("\\", "/")
        if not normalized.startswith(ALLOWED_DIRTY_PREFIXES):
            violations.append(f"{raw_line[:2]} {normalized}")

    if violations:
        sys.stderr.write("检测到审核允许范围之外的仓库改动，触发只读中止保护:\n")
        for item in violations:
            sys.stderr.write(f"  {item}\n")
        return 1

    print("仓库只读检查通过：业务代码、测试、迁移与配置零改动。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="生产标准深度审核驱动与守卫脚本")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看 22 个审核任务状态与预算汇总")
    sub.add_parser("sync", help="解析 out/ 下各报告的会话回执并同步至 STATE.json")

    p_next = sub.add_parser("next", help="列出当前阶段可立即执行的任务 ID")
    p_next.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_prompt = sub.add_parser("prompt", help="拼装指定任务的完整提示词")
    p_prompt.add_argument("task_id", help="任务 ID，如 S01、V01、D3、S13、RPT")
    p_prompt.add_argument("--out", help="可选：写入指定文件路径而非打印到终端")

    p_budget = sub.add_parser("set-budget", help="经用户批准后为 D1～D7 设置付费预算上限")
    p_budget.add_argument("task_id", help="实测任务 ID（D1～D7）")
    p_budget.add_argument("usd", type=float, help="批准的最大美元花费")

    sub.add_parser("check-clean", help="校验审核工作区之外无任何代码或配置改动")
    return parser


def main() -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args()
    handlers = {
        "status": cmd_status,
        "sync": cmd_sync,
        "next": cmd_next,
        "prompt": cmd_prompt,
        "set-budget": cmd_set_budget,
        "check-clean": cmd_check_clean,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
