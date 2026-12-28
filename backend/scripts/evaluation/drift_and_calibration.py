"""Offline model drift comparison & 20-case judge calibration tools (Batch A1c).

Subcommands:
1. ``drift``: compare two 20-case anchor runs (``eval_cost_probe`` JSON or
   ``run_scoreboard`` JSONL + optional trace directory) completely offline.
2. ``export-calibration``: deterministically sample 20 development cases
   (9 pending_semantic_judge + 11 stratified qualitative/boundary cases),
   resolve question criteria and real ``answer_text`` without inventing
   fields missing from scoreboard JSONL, and export a review checklist.
3. ``score-calibration``: import human labels, compute agreement rate against
   ``CALIBRATION_MIN_AGREEMENT`` (0.85), 95% Wilson CI, and a 2x2 confusion matrix.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

CALIBRATION_SAMPLE_SIZE = 20
DEFAULT_CALIBRATION_SEED = 20261228
WORKER = "agent-worker-1"
CONTAINER_SCRIPT = "/tmp/drift_and_calibration.py"


class DriftComparisonError(ValueError):
    """Raised when drift inputs are missing, malformed, or incompatible."""


class CalibrationDataError(ValueError):
    """Raised when calibration inputs are incomplete or invalid."""


def _parse_bool_flag(value: Any, *, field_name: str, case_id: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "1", "yes", "y"}:
            return True
        if norm in {"false", "0", "no", "n"}:
            return False
    raise CalibrationDataError(
        f"case {case_id!r} has invalid boolean {field_name}={value!r}"
    )


def _load_json_or_jsonl(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        data = json.loads(stripped)
        if not isinstance(data, list):
            raise ValueError(f"expected JSON list in {path}")
        return [dict(item) for item in data]
    if stripped.startswith("{") and "\n" not in stripped:
        data = json.loads(stripped)
        if (
            isinstance(data, dict)
            and "items" in data
            and isinstance(data["items"], list)
        ):
            return [dict(item) for item in data["items"]]
        return [dict(data)]
    rows = []
    for line in stripped.splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _load_traces_dir(traces_dir: Path | None) -> dict[str, list[str]]:
    """Load served_models keyed by str(task_id) or case_id from TaskTraceOut JSONs."""
    if traces_dir is None:
        return {}
    mapping: dict[str, list[str]] = {}
    for file in sorted(traces_dir.glob("*.json")):
        payload = json.loads(file.read_text(encoding="utf-8"))
        model_calls = payload.get("model_calls") or []
        models: list[str] = []
        for call in model_calls:
            if not isinstance(call, dict):
                continue
            served = call.get("served_model")
            if (
                isinstance(served, str)
                and served.strip()
                and served.strip() not in models
            ):
                models.append(served.strip())
        task_info = payload.get("task") or {}
        if isinstance(task_info, dict) and task_info.get("id") is not None:
            mapping[f"task:{task_info['id']}"] = models
        mapping[f"stem:{file.stem}"] = models
    return mapping


def load_run_snapshot(path: Path, *, traces_dir: Path | None = None) -> dict[str, Any]:
    """Load either an ``eval_cost_probe`` JSON or a ``run_scoreboard`` JSONL."""
    trace_map = _load_traces_dir(traces_dir)
    raw = path.read_text(encoding="utf-8")
    stripped = raw.strip()
    if (
        stripped.startswith("{")
        and "\n" in stripped
        and '"event"' in stripped.splitlines()[0]
    ):
        # Scoreboard JSONL
        identity: dict[str, Any] = {}
        rows: list[dict[str, Any]] = []
        for line in stripped.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("event") == "identity":
                identity = {k: v for k, v in event.items() if k != "event"}
            elif event.get("event") == "result":
                row = {k: v for k, v in event.items() if k != "event"}
                tid = row.get("task_id")
                if f"task:{tid}" in trace_map:
                    row["served_models"] = trace_map[f"task:{tid}"]
                    row["served_model_source"] = "trace_dir"
                elif f"stem:{row.get('case_id')}" in trace_map:
                    row["served_models"] = trace_map[f"stem:{row.get('case_id')}"]
                    row["served_model_source"] = "trace_dir"
                else:
                    row.setdefault("served_models", None)
                    row["served_model_source"] = "unavailable_in_jsonl"
                rows.append(row)
        return {
            "source_kind": "scoreboard_jsonl",
            "run_id": identity.get("run_id") or path.stem,
            "identity": identity,
            "rows": rows,
        }

    data = json.loads(stripped)
    if not isinstance(data, dict) or "rows" not in data:
        raise DriftComparisonError(f"unrecognized run artifact format: {path}")
    identity = data.get("identity") or {}
    rows = []
    for raw_row in data["rows"]:
        row = dict(raw_row)
        if row.get("served_models") is None and trace_map:
            tid = row.get("task_id")
            if f"task:{tid}" in trace_map:
                row["served_models"] = trace_map[f"task:{tid}"]
                row["served_model_source"] = "trace_dir"
        elif row.get("served_models") is not None:
            row["served_model_source"] = "probe_ledger"
        rows.append(row)
    return {
        "source_kind": "eval_probe_json",
        "run_id": identity.get("run_id") or path.stem,
        "identity": identity,
        "stopped_reason": data.get("stopped_reason"),
        "ledger": data.get("ledger"),
        "rows": rows,
    }


def _rate_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    from scripts.evaluation.run_scoreboard import wilson

    scored = [r for r in rows if r.get("group") != "pending_judge"]
    passed = sum(bool(r.get("passed")) for r in scored)
    total = len(scored)
    rate = round(passed / total, 4) if total else None
    return {
        "executed_total": len(rows),
        "scored": total,
        "passed": passed,
        "rate": rate,
        "ci95": list(wilson(passed, total)) if total else None,
    }


def _format_models(models: Any, *, missing_flag: bool = False) -> str:
    if models is None:
        return "未知"
    if isinstance(models, list):
        cleaned = [str(m) for m in models if m]
        if cleaned:
            return ",".join(cleaned)
        return "未知" if missing_flag else "(无模型调用)"
    return str(models)


def compare_runs_drift(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    anchor_case_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compare two anchor runs offline: pass rates, served_model drift, and regressions."""
    base_rows = {r["case_id"]: r for r in baseline.get("rows", []) if "case_id" in r}
    cand_rows = {r["case_id"]: r for r in candidate.get("rows", []) if "case_id" in r}
    if not base_rows or not cand_rows:
        raise DriftComparisonError("both baseline and candidate runs must contain rows")

    universe = (
        list(anchor_case_ids)
        if anchor_case_ids is not None
        else sorted(set(base_rows) | set(cand_rows))
    )

    base_summary = _rate_summary(list(base_rows.values()))
    cand_summary = _rate_summary(list(cand_rows.values()))
    rate_delta = (
        round(cand_summary["rate"] - base_summary["rate"], 4)
        if base_summary["rate"] is not None and cand_summary["rate"] is not None
        else None
    )

    common_ids = [cid for cid in universe if cid in base_rows and cid in cand_rows]
    common_base = _rate_summary([base_rows[cid] for cid in common_ids])
    common_cand = _rate_summary([cand_rows[cid] for cid in common_ids])
    common_delta = (
        round(common_cand["rate"] - common_base["rate"], 4)
        if common_base["rate"] is not None and common_cand["rate"] is not None
        else None
    )

    # Group comparison on common executed cases
    groups_base: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    groups_cand: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for cid in common_ids:
        grp = str(
            cand_rows[cid].get("group") or base_rows[cid].get("group") or "unknown"
        )
        groups_base[grp].append(base_rows[cid])
        groups_cand[grp].append(cand_rows[cid])
    by_group: dict[str, Any] = {}
    for grp in sorted(groups_base):
        if grp == "pending_judge":
            continue
        gb = _rate_summary(groups_base[grp])
        gc = _rate_summary(groups_cand[grp])
        by_group[grp] = {
            "baseline_passed": gb["passed"],
            "baseline_scored": gb["scored"],
            "candidate_passed": gc["passed"],
            "candidate_scored": gc["scored"],
            "delta_rate": (
                round(gc["rate"] - gb["rate"], 4)
                if gb["rate"] is not None and gc["rate"] is not None
                else None
            ),
        }

    # served_model inventory and per-case changes
    base_model_counts: Counter[str] = Counter()
    cand_model_counts: Counter[str] = Counter()
    for r in base_rows.values():
        models = r.get("served_models")
        if isinstance(models, list):
            for m in models:
                if m:
                    base_model_counts[m] += 1
        elif models is None:
            base_model_counts["未知"] += 1
    for r in cand_rows.values():
        models = r.get("served_models")
        if isinstance(models, list):
            for m in models:
                if m:
                    cand_model_counts[m] += 1
        elif models is None:
            cand_model_counts["未知"] += 1

    model_changes: list[dict[str, Any]] = []
    regressed: list[dict[str, Any]] = []
    recovered: list[dict[str, Any]] = []
    still_failing: list[dict[str, Any]] = []
    not_executed: list[dict[str, Any]] = []

    for cid in universe:
        b = base_rows.get(cid)
        c = cand_rows.get(cid)
        if b is None or c is None:
            not_executed.append(
                {
                    "case_id": cid,
                    "missing_in": "both"
                    if (b is None and c is None)
                    else ("candidate" if c is None else "baseline"),
                }
            )
            continue

        b_models = _format_models(
            b.get("served_models"), missing_flag=bool(b.get("served_model_missing"))
        )
        c_models = _format_models(
            c.get("served_models"), missing_flag=bool(c.get("served_model_missing"))
        )
        if b_models != c_models:
            model_changes.append(
                {
                    "case_id": cid,
                    "baseline_served_models": b_models,
                    "candidate_served_models": c_models,
                }
            )

        if b.get("group") == "pending_judge" or c.get("group") == "pending_judge":
            continue

        b_pass = bool(b.get("passed"))
        c_pass = bool(c.get("passed"))
        entry = {
            "case_id": cid,
            "group": c.get("group") or b.get("group"),
            "baseline_first_failure": b.get("first_failure"),
            "candidate_first_failure": c.get("first_failure"),
            "candidate_violations": list(c.get("violations") or []),
            "baseline_served_models": b_models,
            "candidate_served_models": c_models,
        }
        if b_pass and not c_pass:
            regressed.append(entry)
        elif not b_pass and c_pass:
            recovered.append(entry)
        elif not b_pass and not c_pass:
            still_failing.append(entry)

    return {
        "baseline_run_id": baseline.get("run_id"),
        "candidate_run_id": candidate.get("run_id"),
        "anchor_case_count": len(anchor_case_ids)
        if anchor_case_ids is not None
        else None,
        "baseline_summary": base_summary,
        "candidate_summary": cand_summary,
        "overall_rate_delta": rate_delta,
        "common_cases_summary": {
            "common_count": len(common_ids),
            "baseline": common_base,
            "candidate": common_cand,
            "delta_rate": common_delta,
        },
        "by_group": by_group,
        "served_model_counts": {
            "baseline": dict(base_model_counts),
            "candidate": dict(cand_model_counts),
        },
        "served_model_changes": model_changes,
        "regressed": regressed,
        "recovered": recovered,
        "still_failing": still_failing,
        "not_executed": not_executed,
    }


def render_drift_markdown(report: Mapping[str, Any]) -> str:
    b = report["baseline_summary"]
    c = report["candidate_summary"]
    cm = report["common_cases_summary"]
    lines = [
        f"# 模型漂移离线比对：{report['baseline_run_id']} vs {report['candidate_run_id']}",
        "",
        f"- 基线通过率：{b['passed']}/{b['scored']}（{b['rate']}，95% CI {b['ci95']}，执行 {b['executed_total']} 题）",
        f"- 本次通过率：{c['passed']}/{c['scored']}（{c['rate']}，95% CI {c['ci95']}，执行 {c['executed_total']} 题）",
        f"- 全集通过率差值：`{report['overall_rate_delta']}`；同题交集（{cm['common_count']} 题）差值：`{cm['delta_rate']}`",
        f"- 基线 served_model 分布：`{report['served_model_counts']['baseline']}`",
        f"- 本次 served_model 分布：`{report['served_model_counts']['candidate']}`",
        "",
        "## 逐题翻车清单（基线通过 -> 本次失败）",
        "",
    ]
    if report["regressed"]:
        lines += [
            "| 编号 | 题型 | 基线结果 | 本次出错环节 | 本次差异 | 基线模型 | 本次模型 |",
            "|---|---|---|---|---|---|---|",
        ]
        for row in report["regressed"]:
            lines.append(
                f"| {row['case_id']} | {row['group']} | {row['baseline_first_failure']} | "
                f"{row['candidate_first_failure']} | {','.join(row['candidate_violations'])} | "
                f"{row['baseline_served_models']} | {row['candidate_served_models']} |"
            )
    else:
        lines.append("无翻车题目。")

    lines += ["", "## 模型标识变化题目", ""]
    if report["served_model_changes"]:
        for ch in report["served_model_changes"]:
            lines.append(
                f"- `{ch['case_id']}`: `{ch['baseline_served_models']}` -> `{ch['candidate_served_models']}`"
            )
    else:
        lines.append("无变化。")

    if report["not_executed"]:
        lines += ["", "## 未执行题目（如提前熔断）", ""]
        for item in report["not_executed"]:
            lines.append(f"- `{item['case_id']}`（缺失方：`{item['missing_in']}`）")
    return "\n".join(lines) + "\n"


def extract_case_criteria(case: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Build semantic judge criteria strictly from real EvaluationCase fields."""
    criteria: list[str] = []
    outcome = case.get("expected_outcome")
    if isinstance(outcome, str) and outcome.strip():
        criteria.append(f"预期结论状态：{outcome.strip()}")

    for key, label in (
        ("expected_confirmed_facts", "必须确认的事实"),
        ("expected_supported_claims", "必须支持的结论"),
        ("expected_limitations", "必须说明的局限"),
        ("expected_recommendation_actions", "必须包含的建议动作"),
    ):
        for item in case.get(key) or []:
            if isinstance(item, str) and item.strip():
                criteria.append(f"{label}：{item.strip()}")

    for key, label in (
        ("expected_document_claim_terms", "文档结论必须覆盖关键词"),
        ("expected_document_qualification_terms", "文档限定条件必须覆盖关键词"),
        ("expected_document_limitation_terms", "局限说明必须覆盖关键词"),
    ):
        for entry in case.get(key) or []:
            terms = entry.get("all_of") if isinstance(entry, dict) else None
            if isinstance(terms, list) and terms:
                criteria.append(f"{label}：{' + '.join(str(t) for t in terms)}")

    cites = case.get("expected_citation_documents") or []
    if cites:
        criteria.append("必须引用文档：" + ", ".join(str(c) for c in cites))

    if not criteria:
        for req in case.get("expected_query_requirements") or []:
            if isinstance(req, str) and req.strip():
                criteria.append(f"查询要点：{req.strip()}")

    forbidden: list[str] = []
    for key in ("forbidden_claims", "forbidden_answer_terms"):
        for item in case.get(key) or []:
            if isinstance(item, str) and item.strip() and item.strip() not in forbidden:
                forbidden.append(item.strip())
    return criteria, forbidden


def _stable_sort_key(seed: int, case_id: str) -> str:
    return hashlib.sha256(f"{seed}:{case_id}".encode()).hexdigest()


def select_calibration_cases(
    cases: Sequence[Mapping[str, Any]],
    *,
    available_case_ids: set[str] | None = None,
    run_rows_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    seed: int = DEFAULT_CALIBRATION_SEED,
    include_heldout_pending: bool = False,
    target_size: int = CALIBRATION_SAMPLE_SIZE,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Select 20 cases: all dev pending_semantic_judge (9) + 11 stratified supplements."""
    from scripts.evaluation.run_scoreboard import group_of

    notes: list[str] = []
    eligible = []
    for c in cases:
        cid = c.get("case_id")
        if not isinstance(cid, str):
            continue
        if available_case_ids is not None and cid not in available_case_ids:
            continue
        eligible.append(dict(c))

    layer1 = [
        c
        for c in eligible
        if c.get("answer_judgment") == "pending_semantic_judge"
        and (include_heldout_pending or c.get("split") == "development")
    ]
    layer1.sort(key=lambda c: c["case_id"])
    layer1_ids = {c["case_id"] for c in layer1}
    need = target_size - len(layer1)
    if need < 0:
        raise CalibrationDataError(
            f"pending_semantic_judge count ({len(layer1)}) exceeds target_size ({target_size})"
        )

    # Stratified quotas for the supplemental qualitative/boundary layer
    if need == 11:
        quotas = [("knowledge_only", 5), ("hybrid", 4), ("out_of_scope", 2)]
    elif need == 9:
        quotas = [("knowledge_only", 4), ("hybrid", 3), ("out_of_scope", 2)]
    else:
        quotas = [("knowledge_only", need)]

    dev_pool = [
        c
        for c in eligible
        if c.get("split") == "development"
        and c["case_id"] not in layer1_ids
        and c.get("evaluation_kind") != "security_rejection"
    ]

    selected_supp: list[dict[str, Any]] = []
    chosen_ids = set(layer1_ids)

    def _pick_from_pool(pool: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
        if not pool or count <= 0:
            return []
        # When run results are supplied, prefer mixing failed and passed cases
        # so judge calibration sees both error modes and passes.
        if run_rows_by_id:
            failed = [
                c
                for c in pool
                if (c["case_id"] in run_rows_by_id)
                and not bool(run_rows_by_id[c["case_id"]].get("passed"))
            ]
            passed = [c for c in pool if c not in failed]
            failed.sort(key=lambda c: _stable_sort_key(seed, c["case_id"]))
            passed.sort(key=lambda c: _stable_sort_key(seed, c["case_id"]))
            picked: list[dict[str, Any]] = []
            # Interleave failed/passed up to count
            f_idx, p_idx = 0, 0
            want_failed = True
            while len(picked) < count and (f_idx < len(failed) or p_idx < len(passed)):
                if want_failed and f_idx < len(failed):
                    picked.append(failed[f_idx])
                    f_idx += 1
                elif p_idx < len(passed):
                    picked.append(passed[p_idx])
                    p_idx += 1
                elif f_idx < len(failed):
                    picked.append(failed[f_idx])
                    f_idx += 1
                want_failed = not want_failed
            return picked
        ordered = sorted(pool, key=lambda c: _stable_sort_key(seed, c["case_id"]))
        return ordered[:count]

    for target_group, quota in quotas:
        candidates = [
            c
            for c in dev_pool
            if c["case_id"] not in chosen_ids and group_of(c) == target_group
        ]
        picked = _pick_from_pool(candidates, quota)
        for item in picked:
            item_copy = dict(item)
            item_copy["_sample_tier"] = f"supplemental:{target_group}"
            selected_supp.append(item_copy)
            chosen_ids.add(item["case_id"])
        if len(picked) < quota:
            notes.append(
                f"group {target_group} yielded {len(picked)}/{quota} eligible cases"
            )

    remaining = target_size - len(layer1) - len(selected_supp)
    if remaining > 0:
        fallback_pool = [
            c
            for c in dev_pool
            if c["case_id"] not in chosen_ids
            and group_of(c)
            in {
                "knowledge_only",
                "hybrid",
                "out_of_scope",
                "unauthorized",
                "clarification",
                "multi_turn",
                "data_only",
            }
        ]
        extra = _pick_from_pool(fallback_pool, remaining)
        for item in extra:
            item_copy = dict(item)
            item_copy["_sample_tier"] = f"supplemental_fallback:{group_of(item)}"
            selected_supp.append(item_copy)
            chosen_ids.add(item["case_id"])
        notes.append(
            f"used {len(extra)} fallback development cases to reach {target_size}"
        )

    tagged_layer1 = [{**c, "_sample_tier": "pending_semantic_judge"} for c in layer1]
    combined = tagged_layer1 + selected_supp
    if len(combined) != target_size:
        raise CalibrationDataError(
            f"cannot assemble {target_size} calibration cases from eligible pool (got {len(combined)})"
        )
    return combined, notes


def _load_answers_file(path: Path) -> dict[str, dict[str, Any]]:
    rows = _load_json_or_jsonl(path)
    answers: dict[str, dict[str, Any]] = {}
    for row in rows:
        cid = row.get("case_id")
        if not isinstance(cid, str) or not cid.strip():
            continue
        answers[cid] = {
            "task_id": row.get("task_id"),
            "answer_text": str(row.get("answer_text") or ""),
            "held_for_review": bool(row.get("held_for_review", False)),
        }
    return answers


def _load_judge_results_file(path: Path) -> dict[str, dict[str, Any]]:
    rows = _load_json_or_jsonl(path)
    verdicts: dict[str, dict[str, Any]] = {}
    for row in rows:
        cid = row.get("case_id")
        if not isinstance(cid, str) or not cid.strip():
            continue
        raw_passed = row.get("judge_passed", row.get("passed"))
        verdicts[cid] = {
            "judge_passed": _parse_bool_flag(
                raw_passed, field_name="judge_passed", case_id=cid
            ),
            "judge_confidence": row.get("judge_confidence", row.get("confidence")),
            "judge_reason": row.get("judge_reason", row.get("reason")),
        }
    return verdicts


def _fetch_answers_from_db_container(
    task_map: dict[str, int],
) -> dict[str, dict[str, Any]]:
    subprocess.run(
        ["docker", "cp", str(Path(__file__).resolve()), f"{WORKER}:{CONTAINER_SCRIPT}"],
        check=True,
        capture_output=True,
    )
    proc = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "PYTHONPATH=/app",
            WORKER,
            "python",
            "-u",
            CONTAINER_SCRIPT,
            "--fetch-answers-container",
        ],
        input=json.dumps({"task_map": task_map}, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        tail = (proc.stdout.strip() or proc.stderr.strip())[-300:]
        raise CalibrationDataError(f"failed to fetch answers from DB: {tail}")
    data = json.loads(proc.stdout)
    return data["answers"]


def _fetch_answers_in_container(payload: dict[str, Any]) -> None:
    from app.db.session import SessionLocal, set_tenant_scope
    from app.modules.reporting.schemas import FinalAnalysisReport
    from app.modules.workflow.models import AnalysisTask
    from pydantic import ValidationError
    from sqlalchemy import text

    task_map: dict[str, int] = payload["task_map"]
    answers: dict[str, dict[str, Any]] = {}
    with SessionLocal() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        for case_id, task_id in task_map.items():
            task = db.get(AnalysisTask, task_id)
            if task is None:
                continue
            if task.company_id is not None:
                set_tenant_scope(db, task.company_id)
            result_data = task.result_data or {}
            raw_report = task.report
            report_text = ""
            if raw_report is not None:
                try:
                    report_obj = FinalAnalysisReport.model_validate(raw_report)
                    report_text = report_obj.model_dump_json()
                except ValidationError:
                    report_text = json.dumps(raw_report, ensure_ascii=False)
            answer_text = "\n".join(
                filter(None, [str(result_data.get("answer") or ""), report_text])
            )
            answers[case_id] = {
                "task_id": task_id,
                "answer_text": answer_text,
                "held_for_review": task.status == "awaiting_review",
            }
    print(json.dumps({"answers": answers}, ensure_ascii=False), flush=True)


def build_calibration_export(
    *,
    cases: Sequence[Mapping[str, Any]],
    answers_by_case: Mapping[str, Mapping[str, Any]],
    judge_by_case: Mapping[str, Mapping[str, Any]] | None = None,
    run_rows_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    seed: int = DEFAULT_CALIBRATION_SEED,
    include_heldout_pending: bool = False,
    allow_empty_judge: bool = False,
    blind: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    available_ids = {
        cid
        for cid, info in answers_by_case.items()
        if str(info.get("answer_text") or "").strip()
    }
    selected, notes = select_calibration_cases(
        cases,
        available_case_ids=available_ids,
        run_rows_by_id=run_rows_by_id,
        seed=seed,
        include_heldout_pending=include_heldout_pending,
    )

    review_items: list[dict[str, Any]] = []
    judge_keys: list[dict[str, Any]] = []
    for case in selected:
        cid = case["case_id"]
        ans = answers_by_case[cid]
        criteria, forbidden = extract_case_criteria(case)
        verdict = (judge_by_case or {}).get(cid)
        if verdict is None and not allow_empty_judge:
            raise CalibrationDataError(
                f"missing judge verdict for case {cid!r}; pass --judge-results or --allow-empty-judge"
            )
        judge_passed = verdict.get("judge_passed") if verdict else None
        judge_conf = verdict.get("judge_confidence") if verdict else None
        judge_reason = verdict.get("judge_reason") if verdict else None

        judge_keys.append(
            {
                "case_id": cid,
                "judge_passed": judge_passed,
                "judge_confidence": judge_conf,
                "judge_reason": judge_reason,
            }
        )
        review_items.append(
            {
                "case_id": cid,
                "sample_tier": case["_sample_tier"],
                "split": case["split"],
                "task_id": ans.get("task_id"),
                "held_for_review": bool(ans.get("held_for_review", False)),
                "question": case["question"],
                "answer_text": ans["answer_text"],
                "reference_criteria": criteria,
                "forbidden_claims": forbidden,
                "judge_passed": None if blind else judge_passed,
                "judge_confidence": None if blind else judge_conf,
                "judge_reason": None if blind else judge_reason,
                "human_passed": None,
                "human_note": "",
            }
        )
    return review_items, judge_keys, notes


def score_calibration_records(
    reviewed_rows: Sequence[Mapping[str, Any]],
    *,
    judge_key_rows: Sequence[Mapping[str, Any]] | None = None,
    min_agreement: float = 0.85,
    expected_count: int = CALIBRATION_SAMPLE_SIZE,
) -> dict[str, Any]:
    from app.modules.evaluation.semantic_judge import (
        CalibrationItem,
        evaluate_judge_calibration,
    )
    from scripts.evaluation.run_scoreboard import wilson

    if len(reviewed_rows) != expected_count:
        raise CalibrationDataError(
            f"expected {expected_count} reviewed items, got {len(reviewed_rows)}"
        )
    key_by_id = {
        str(item["case_id"]): item
        for item in (judge_key_rows or [])
        if item.get("case_id")
    }

    seen: set[str] = set()
    items: list[CalibrationItem] = []
    disagreements: list[dict[str, Any]] = []
    both_pass = judge_fp = judge_fn = both_fail = 0

    for row in reviewed_rows:
        cid = str(row.get("case_id") or "").strip()
        if not cid:
            raise CalibrationDataError("reviewed row missing case_id")
        if cid in seen:
            raise CalibrationDataError(f"duplicate case_id in reviewed rows: {cid}")
        seen.add(cid)

        human_passed = _parse_bool_flag(
            row.get("human_passed"), field_name="human_passed", case_id=cid
        )
        raw_judge = row.get("judge_passed")
        if raw_judge in (None, "") and cid in key_by_id:
            raw_judge = key_by_id[cid].get("judge_passed")
        judge_passed = _parse_bool_flag(
            raw_judge, field_name="judge_passed", case_id=cid
        )

        items.append(
            CalibrationItem(
                case_id=cid,
                human_passed=human_passed,
                judge_passed=judge_passed,
            )
        )
        if human_passed and judge_passed:
            both_pass += 1
        elif not human_passed and judge_passed:
            judge_fp += 1
        elif human_passed and not judge_passed:
            judge_fn += 1
        else:
            both_fail += 1

        if human_passed != judge_passed:
            disagreements.append(
                {
                    "case_id": cid,
                    "human_passed": human_passed,
                    "judge_passed": judge_passed,
                    "human_note": row.get("human_note", ""),
                    "judge_reason": (
                        key_by_id[cid].get("judge_reason")
                        if cid in key_by_id
                        else row.get("judge_reason")
                    ),
                }
            )

    report = evaluate_judge_calibration(items, min_agreement=min_agreement)
    ci95 = wilson(report.agreed, report.total)
    return {
        "total": report.total,
        "agreed": report.agreed,
        "agreement_rate": report.agreement_rate,
        "ci95": list(ci95) if ci95 is not None else None,
        "min_required_rate": report.min_required_rate,
        "calibrated": report.calibrated,
        "confusion_matrix": {
            "both_pass": both_pass,
            "judge_false_positive": judge_fp,
            "judge_false_negative": judge_fn,
            "both_fail": both_fail,
        },
        "disagreements": disagreements,
    }


def _read_reviewed_file(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8", newline="") as fh:
            return [dict(row) for row in csv.DictReader(fh)]
    return _load_json_or_jsonl(path)


def _write_calibration_files(
    *,
    out_dir: Path,
    name: str,
    review_items: Sequence[Mapping[str, Any]],
    judge_keys: Sequence[Mapping[str, Any]],
    notes: Sequence[str],
    blind: bool,
) -> tuple[Path, Path, Path | None]:
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / f"{name}_review.jsonl"
    csv_path = out_dir / f"{name}_review.csv"
    key_path = (out_dir / f"{name}_judge_key.jsonl") if blind else None

    jsonl_path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in review_items),
        encoding="utf-8",
    )
    fieldnames = [
        "case_id",
        "sample_tier",
        "split",
        "task_id",
        "held_for_review",
        "question",
        "answer_text",
        "reference_criteria",
        "forbidden_claims",
        "judge_passed",
        "judge_confidence",
        "judge_reason",
        "human_passed",
        "human_note",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for item in review_items:
            row = dict(item)
            row["reference_criteria"] = json.dumps(
                row["reference_criteria"], ensure_ascii=False
            )
            row["forbidden_claims"] = json.dumps(
                row["forbidden_claims"], ensure_ascii=False
            )
            writer.writerow(row)
    if key_path is not None:
        key_path.write_text(
            "".join(json.dumps(k, ensure_ascii=False) + "\n" for k in judge_keys),
            encoding="utf-8",
        )
    meta_path = out_dir / f"{name}_meta.json"
    meta_path.write_text(
        json.dumps(
            {
                "count": len(review_items),
                "blind": blind,
                "notes": list(notes),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return jsonl_path, csv_path, key_path


def render_calibration_markdown(result: Mapping[str, Any], *, name: str) -> str:
    cm = result["confusion_matrix"]
    lines = [
        f"# 20 条语义裁判人工校准报告：{name}",
        "",
        f"- 一致率：`{result['agreed']}/{result['total']} = {result['agreement_rate']}`（门槛 `{result['min_required_rate']}`，是否达标：`{'是' if result['calibrated'] else '否'}`）",
        f"- 95% Wilson 置信区间：`{result['ci95']}`（提示：20 条样本区间仍较宽，达标后仍建议定期复抽）",
        f"- 混淆矩阵：双方通过 `{cm['both_pass']}` / 裁判误放 `{cm['judge_false_positive']}` / 裁判误杀 `{cm['judge_false_negative']}` / 双方不通过 `{cm['both_fail']}`",
        "",
        "## 分歧样本明细",
        "",
    ]
    if result["disagreements"]:
        for item in result["disagreements"]:
            lines.append(
                f"- `{item['case_id']}`: human={item['human_passed']}, judge={item['judge_passed']}, note={item.get('human_note') or '-'}"
            )
    else:
        lines.append("无分歧样本。")
    return "\n".join(lines) + "\n"


def _cmd_drift(args: argparse.Namespace) -> int:
    anchor_ids: list[str] | None = None
    if args.anchor is not None:
        from scripts.evaluation.eval_cost_probe import load_anchor_manifest

        anchor_ids = list(load_anchor_manifest(args.anchor)["case_ids"])
    baseline = load_run_snapshot(args.baseline, traces_dir=args.baseline_traces)
    candidate = load_run_snapshot(args.candidate, traces_dir=args.candidate_traces)
    report = compare_runs_drift(baseline, candidate, anchor_case_ids=anchor_ids)
    out_dir: Path = args.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{report['baseline_run_id']}_vs_{report['candidate_run_id']}"
    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    md_path.write_text(render_drift_markdown(report), encoding="utf-8")
    print(f"drift json: {json_path}")
    print(f"drift md: {md_path}")
    return 0


def _cmd_export_calibration(args: argparse.Namespace) -> int:
    case_file = json.loads(args.cases.read_bytes())
    cases = case_file["cases"]
    run_rows_by_id: dict[str, dict[str, Any]] = {}
    task_map: dict[str, int] = {}
    if args.run_artifact is not None:
        snap = load_run_snapshot(args.run_artifact)
        for row in snap["rows"]:
            cid = row.get("case_id")
            if isinstance(cid, str):
                run_rows_by_id[cid] = row
                if isinstance(row.get("task_id"), int):
                    task_map[cid] = row["task_id"]

    if args.answers_file is not None:
        answers_by_case = _load_answers_file(args.answers_file)
    elif args.from_db:
        if not task_map:
            raise CalibrationDataError(
                "--from-db requires --run-artifact with task_ids"
            )
        answers_by_case = _fetch_answers_from_db_container(task_map)
    else:
        raise CalibrationDataError(
            "must provide --answers-file (offline) or --from-db (live container)"
        )

    judge_by_case: dict[str, dict[str, Any]] | None = None
    if args.judge_results is not None:
        judge_by_case = _load_judge_results_file(args.judge_results)

    review_items, judge_keys, notes = build_calibration_export(
        cases=cases,
        answers_by_case=answers_by_case,
        judge_by_case=judge_by_case,
        run_rows_by_id=run_rows_by_id or None,
        seed=args.seed,
        include_heldout_pending=args.include_heldout_pending,
        allow_empty_judge=args.allow_empty_judge,
        blind=args.blind,
    )
    jsonl_path, csv_path, key_path = _write_calibration_files(
        out_dir=args.output_dir,
        name=args.name,
        review_items=review_items,
        judge_keys=judge_keys,
        notes=notes,
        blind=args.blind,
    )
    print(f"review jsonl: {jsonl_path}")
    print(f"review csv: {csv_path}")
    if key_path is not None:
        print(f"judge key: {key_path}")
    return 0


def _cmd_score_calibration(args: argparse.Namespace) -> int:
    reviewed_rows = _read_reviewed_file(args.reviewed)
    judge_key_rows = (
        _load_json_or_jsonl(args.judge_key) if args.judge_key is not None else None
    )
    result = score_calibration_records(
        reviewed_rows,
        judge_key_rows=judge_key_rows,
        min_agreement=args.min_agreement,
    )
    out_dir: Path = args.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = args.name or args.reviewed.stem
    json_path = out_dir / f"{stem}_score.json"
    md_path = out_dir / f"{stem}_score.md"
    json_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    md_path.write_text(render_calibration_markdown(result, name=stem), encoding="utf-8")
    print(f"score json: {json_path}")
    print(f"score md: {md_path}")
    return 0 if result["calibrated"] else 1


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[3]
    if str(root / "backend") not in sys.path:
        sys.path.insert(0, str(root / "backend"))

    parser = argparse.ArgumentParser(
        description="Batch A1c offline model drift & 20-case judge calibration tools"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_drift = sub.add_parser("drift", help="Offline comparison between two anchor runs")
    p_drift.add_argument("--baseline", type=Path, required=True)
    p_drift.add_argument("--candidate", type=Path, required=True)
    p_drift.add_argument(
        "--anchor",
        type=Path,
        default=root
        / "backend/tests/fixtures/evaluation_scoreboard/drift_anchor_v1.json",
    )
    p_drift.add_argument("--baseline-traces", type=Path, default=None)
    p_drift.add_argument("--candidate-traces", type=Path, default=None)
    p_drift.add_argument(
        "--output-dir", type=Path, default=root / "artifacts/eval_drift"
    )

    p_export = sub.add_parser(
        "export-calibration",
        help="Export 20-case stratified human calibration checklist",
    )
    p_export.add_argument(
        "--cases",
        type=Path,
        default=root
        / "backend/tests/fixtures/evaluation_scoreboard/business_gold_v15.json",
    )
    p_export.add_argument("--run-artifact", type=Path, default=None)
    p_export.add_argument("--answers-file", type=Path, default=None)
    p_export.add_argument("--from-db", action="store_true")
    p_export.add_argument("--judge-results", type=Path, default=None)
    p_export.add_argument("--allow-empty-judge", action="store_true")
    p_export.add_argument("--blind", action="store_true")
    p_export.add_argument("--seed", type=int, default=DEFAULT_CALIBRATION_SEED)
    p_export.add_argument("--include-heldout-pending", action="store_true")
    p_export.add_argument(
        "--output-dir", type=Path, default=root / "artifacts/eval_calibration"
    )
    p_export.add_argument("--name", required=True)

    p_score = sub.add_parser(
        "score-calibration",
        help="Compute agreement rate, 95%% Wilson CI, and confusion matrix",
    )
    p_score.add_argument("--reviewed", type=Path, required=True)
    p_score.add_argument("--judge-key", type=Path, default=None)
    p_score.add_argument("--min-agreement", type=float, default=0.85)
    p_score.add_argument("--name", default=None)
    p_score.add_argument(
        "--output-dir", type=Path, default=root / "artifacts/eval_calibration"
    )

    args = parser.parse_args(argv)
    if args.command == "drift":
        return _cmd_drift(args)
    if args.command == "export-calibration":
        return _cmd_export_calibration(args)
    return _cmd_score_calibration(args)


if __name__ == "__main__":
    if "--fetch-answers-container" in sys.argv:
        try:
            _fetch_answers_in_container(json.load(sys.stdin))
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"error": type(error).__name__}), flush=True)
            sys.exit(1)
    else:
        sys.exit(main())
