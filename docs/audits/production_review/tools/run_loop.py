"""无人值守续跑：按阶段取待跑任务 → 起 agy 会话 → 等回执 → sync → 只读检查 → 下一批，直到 done 或需要人处理。

用法（仓库根目录）：python313 docs/audits/production_review/tools/run_loop.py [--model M] [--parallel N] [--dry-run]
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import re
import subprocess
import sys
import time

from driver import ALLOWED_DIRTY_PREFIXES, AUD_DIR, REPO_DIR, _configure_utf8_stdio, build_prompt, load_state

AGY = r"C:\Users\qyf21\AppData\Local\agy\bin\agy.exe"
PY = sys.executable
DRIVER = str(AUD_DIR / "tools" / "driver.py")
RUNS = AUD_DIR / "runs"
LOG = RUNS / "loop.log"
MAX_ATTEMPTS = 3  # 同一任务（含 INCOMPLETE 续跑）最多起 3 次会话
QUOTA_WORDS = ("quota", "rate limit", "resource exhausted", "429", "额度")
# 实测会起容器、重建镜像，并行会互相抢；其他阶段只读，可以并行
STAGE_PARALLEL_CAP = {"measure": 1}


def log(msg: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def driver(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([PY, DRIVER, *args], cwd=REPO_DIR, capture_output=True, text=True, encoding="utf-8")


def run_task(task_id: str, attempt: int, model: str, timeout_s: int, dry: bool) -> tuple[str, str]:
    prompt_file = RUNS / f"{task_id}.a{attempt}.prompt.md"
    prompt_file.write_text(build_prompt(task_id), encoding="utf-8")
    rel = prompt_file.relative_to(REPO_DIR).as_posix()
    cmd = [
        AGY, "-p",
        f"读取文件 {rel} 并严格执行其中的全部指令。这是无人值守会话，不要提问，按文件要求把结果写入指定输出文件。",
        "--model", model, "--mode", "accept-edits", "--dangerously-skip-permissions",
        "--print-timeout", f"{timeout_s}s",
    ]
    if dry:
        return task_id, "dry-run: " + " ".join(cmd[3:])
    out_file = RUNS / f"{task_id}.a{attempt}.out.txt"
    try:
        proc = subprocess.run(cmd, cwd=REPO_DIR, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout_s + 300)
        text = (proc.stdout or "") + (proc.stderr or "")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        text, code = "agy 进程超时被终止", -1
    out_file.write_text(text, encoding="utf-8")
    return task_id, f"exit={code} tail={text[-300:].strip()!r}"


def outside_snapshot() -> dict[str, object]:
    """审核区以外的未提交改动 {路径: (状态, 修改时间)}，外加 HEAD；用来发现批次期间谁动了代码。"""
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_DIR, capture_output=True, text=True).stdout.strip()
    porcelain = subprocess.run(["git", "-c", "core.quotepath=false", "status", "--porcelain", "-uall"],
                               cwd=REPO_DIR, capture_output=True, text=True, encoding="utf-8").stdout
    snap: dict[str, object] = {"HEAD": head}
    for line in porcelain.splitlines():
        path = line[3:].split(" -> ")[-1].strip('"')
        if path.startswith(ALLOWED_DIRTY_PREFIXES):
            continue
        p = REPO_DIR / path
        snap[path] = (line[:2], p.stat().st_mtime_ns if p.exists() else None)
    return snap


def quota_reset_at(text: str) -> datetime | None:
    """额度报错返回恢复时间；不是额度报错返回 None。"""
    if not any(w in text.lower() for w in QUOTA_WORDS):
        return None
    m = re.search(r"Resets in (?:(\d+)h)?(?:(\d+)m)?", text)
    hours, minutes = (int(m.group(1) or 0), int(m.group(2) or 0)) if m else (1, 0)
    return datetime.now() + timedelta(hours=hours, minutes=minutes + 2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="gemini-4-hydrogen-high,claude-sonnet-5-5-medium",
                    help="按顺序优先使用；某个额度用完自动换下一个，全用完就等最早恢复的那个")
    ap.add_argument("--parallel", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=2400, help="单个会话秒数")
    ap.add_argument("--max-wait-hours", type=float, default=120, help="等额度累计超过这么久就停")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    _configure_utf8_stdio()
    RUNS.mkdir(exist_ok=True)
    attempts: dict[str, int] = {}
    models = args.models.split(",")
    blocked_until: dict[str, datetime] = {}
    waited = timedelta()

    while True:
        now = datetime.now()
        usable = [m for m in models if blocked_until.get(m, now) <= now]
        if not usable:
            wake = min(blocked_until.values())
            if waited + (wake - now) > timedelta(hours=args.max_wait_hours):
                log(f"停止：所有模型额度用完，最早 {wake:%m-%d %H:%M} 恢复，超过最长等待 {args.max_wait_hours}h。")
                return 3
            log(f"所有模型额度用完，等到 {wake:%m-%d %H:%M} 再继续。")
            time.sleep(max(60.0, (wake - now).total_seconds()))
            waited += wake - now
            continue
        model = usable[0]
        driver("sync")  # 回执格式错只打日志，不阻塞
        nxt = json.loads(driver("next", "--json").stdout)
        stage, ready = nxt["stage"], nxt["ready_tasks"]
        if stage == "done":
            log("全部阶段完成。")
            return 0
        exhausted = [t for t in ready if attempts.get(t, 0) >= MAX_ATTEMPTS]
        if exhausted:
            log(f"停止：{exhausted} 已起 {MAX_ATTEMPTS} 次会话仍未 COMPLETE，需要人看 runs/ 下的输出。")
            return 2
        before = outside_snapshot()
        if stage == "measure" and len(before) > 1 and not args.dry_run:
            # 实测会用当前工作区代码重建容器，半成品改动会污染结果
            log(f"实测暂停：工作区有未提交改动 {sorted(before)[:5]}…，提交或暂存后自动继续（30 分钟后再查）。")
            time.sleep(1800)
            continue
        parallel = min(args.parallel, STAGE_PARALLEL_CAP.get(stage, args.parallel))
        batch = ready[:parallel]
        for t in batch:
            attempts[t] = attempts.get(t, 0) + 1
        log(f"阶段 {stage}：启动 {batch}（模型 {model}）")
        with ThreadPoolExecutor(len(batch)) as pool:
            results = list(pool.map(
                lambda t: run_task(t, attempts[t], model, args.timeout, args.dry_run), batch))
        for task_id, summary in results:
            log(f"{task_id} 结束：{summary}")
            reset = quota_reset_at(summary)
            if reset:
                attempts[task_id] -= 1  # 额度失败不算一次尝试
                blocked_until[model] = max(reset, blocked_until.get(model, reset))
        if args.dry_run:
            return 0
        if model in blocked_until and blocked_until[model] > datetime.now():
            log(f"{model} 额度用完，{blocked_until[model]:%m-%d %H:%M} 恢复。")
        after = outside_snapshot()
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        if changed:
            # 用户可能同时在主目录做 R5，无法区分是谁改的，只记录不停止
            log(f"注意：批次 {batch} 期间审核区外有变化，请核对是不是你自己的改动：{changed}")
        state = load_state()
        if state["total_spent_usd"] > state["total_approved_budget_usd"] + 1e-6:
            log(f"停止：累计花费 ${state['total_spent_usd']} 超过批准总额 ${state['total_approved_budget_usd']}")
            return 5


if __name__ == "__main__":
    raise SystemExit(main())
