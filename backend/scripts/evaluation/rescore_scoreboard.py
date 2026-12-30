"""Offline, read-only scoreboard rescorer comparing legacy vs A1 scoring rules.

Reads persisted ``AnalysisTask`` records inside a ``REPEATABLE READ, READ ONLY``
transaction, evaluates each task against its ``EvaluationCase`` under both the
pre-A1 scoring ruler and the current A1 scoring ruler, and prints deterministic
JSON with totals, flipped cases, skipped unfinished tasks, and event mismatches
(without exposing question or answer text).

Never starts tasks, never writes to the database, and never calls any model.

Run from backend/:
    python -m scripts.evaluation.rescore_scoreboard --cases evaluation_scoreboard/business_gold_v15.json --events ../artifacts/scoreboard/run.jsonl
    python -m scripts.evaluation.rescore_scoreboard --cases evaluation_scoreboard/business_gold_v15.json --since 2026-12-28
    python -m scripts.evaluation.rescore_scoreboard --cases evaluation_scoreboard/business_gold_v15.json --pair 101:case-id
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.db.session import SessionLocal, set_tenant_scope
from app.main import app as _app  # noqa: F401 - register ORM models
from app.modules.conversations.models import Conversation
from app.modules.evaluation import business as business_module
from app.modules.evaluation.business import evaluate_case
from app.modules.evaluation.business_schemas import (
    CheckStatus,
    EvaluationCase,
    EvaluationCaseResult,
    EvaluationObservation,
)
from app.modules.evaluation.observation import (
    _TERMINAL_OUTCOMES,
    observation_from_persisted_task,
)
from app.modules.workflow.models import AnalysisTask
from scripts.evaluation.replay_reviewer import parse_case_id_from_title
from scripts.evaluation.run_scoreboard import _approved_answer, group_of
from sqlalchemy import select, text
from sqlalchemy.orm import Session

_EVALUABLE_TASK_STATUSES = frozenset(_TERMINAL_OUTCOMES) | {"awaiting_review"}
_NO_EVENTS_NOTE = "不含没有任务的题"
_REUSED_EVENT_SCORE_SOURCE = "沿用原结果"


@dataclass(frozen=True)
class ScoreboardEventResult:
    case_id: str
    task_id: int | None
    passed: bool
    timed_out: bool = False
    status: str | None = None
    violations: tuple[str, ...] = ()


def _legacy_canonical_entity_scope(value: str) -> str:
    normalized = value.strip()
    if (
        normalized.endswith("区")
        and normalized[:-1] in business_module._REGISTERED_REGION_NAMES
    ):
        return normalized[:-1]
    for suffix in ("品类", "区"):
        if normalized.endswith(suffix) and len(normalized) > len(suffix) + 1:
            return normalized[: -len(suffix)]
    return normalized


def _legacy_canonical_period(value: str | None) -> str | None:
    if value is None:
        return None
    text_val = "".join(value.split()).removesuffix("bymonth")
    text_val = re.sub(r"^(\d{4})年全年$", r"\1", text_val)
    return re.sub(
        r"^(\d{4})年第([一二三四])季度$",
        lambda match: f"{match[1]}-Q{business_module._QUARTER_NUMBERS[match[2]]}",
        text_val,
    )


def _legacy_evidence_sources_status(
    required: Sequence[str] | None,
    actual: Sequence[str] | None,
    **_kwargs: Any,
) -> CheckStatus | None:
    if required is None:
        return None
    if actual is None:
        return "unknown"
    if not required:
        return "passed" if not actual else "failed"
    return "passed" if set(required).issubset(set(actual)) else "failed"


def evaluate_case_legacy(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """Evaluate one observation under the pre-A1 scoring ruler."""
    with patch.multiple(
        business_module,
        _canonical_entity_scope=_legacy_canonical_entity_scope,
        _canonical_period=_legacy_canonical_period,
        _evidence_sources_status=_legacy_evidence_sources_status,
    ):
        return evaluate_case(case, observation)


def _reset_tenant_scope(db: Session, company_id: int | None) -> None:
    if (
        isinstance(company_id, int)
        and not isinstance(company_id, bool)
        and company_id > 0
    ):
        set_tenant_scope(db, company_id)
    else:
        db.info.pop("tenant_company_id", None)
        db.execute(
            text("SELECT set_config('app.company_id', :company_id, true)"),
            {"company_id": ""},
        )


def resolve_cases_path(raw_path: Path) -> Path:
    if raw_path.is_file():
        return raw_path
    candidate = BACKEND_ROOT / "tests" / "fixtures" / raw_path
    if candidate.is_file():
        return candidate
    raise FileNotFoundError(f"cases fixture not found: {raw_path}")


def load_cases_by_id(cases_path: Path) -> dict[str, tuple[EvaluationCase, str]]:
    payload = json.loads(cases_path.read_text(encoding="utf-8"))
    raw_cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(raw_cases, list):
        raise TypeError(f"invalid fixture format: {cases_path}")
    loaded: dict[str, tuple[EvaluationCase, str]] = {}
    for raw_case in raw_cases:
        if not isinstance(raw_case, dict):
            continue
        case = EvaluationCase.model_validate(raw_case)
        loaded[case.case_id] = (case, group_of(raw_case))
    return loaded


def parse_task_case_pair(raw: str) -> tuple[int, str]:
    parts = raw.split(":", maxsplit=1)
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        raise ValueError(f"expected TASK_ID:CASE_ID, got: {raw!r}")
    return int(parts[0].strip()), parts[1].strip()


def load_event_results(events_path: Path) -> list[ScoreboardEventResult]:
    results: list[ScoreboardEventResult] = []
    for line in events_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict) or event.get("event") != "result":
            continue
        case_id = event.get("case_id")
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError(f"missing case_id in result event: {event!r}")
        raw_task_id = event.get("task_id")
        if raw_task_id is None:
            task_id = None
        elif isinstance(raw_task_id, int) and not isinstance(raw_task_id, bool):
            task_id = raw_task_id
        else:
            raise ValueError(f"invalid task_id in result event: {raw_task_id!r}")
        raw_violations = event.get("violations") or []
        violations = tuple(sorted(str(v) for v in raw_violations if isinstance(v, str)))
        status = event.get("status")
        results.append(
            ScoreboardEventResult(
                case_id=case_id.strip(),
                task_id=task_id,
                passed=bool(event.get("passed")),
                timed_out=bool(event.get("timed_out")),
                status=status if isinstance(status, str) else None,
                violations=violations,
            )
        )
    return results


def _resolve_target_pairs(
    db: Session,
    *,
    pairs: Sequence[tuple[int, str]] | None = None,
    task_ids: Sequence[int] | None = None,
    since: datetime | None = None,
) -> list[tuple[AnalysisTask, str]]:
    if pairs:
        requested_ids = sorted({tid for tid, _ in pairs})
        tasks_by_id = {
            task.id: task
            for task in db.scalars(
                select(AnalysisTask).where(AnalysisTask.id.in_(requested_ids))
            )
        }
        resolved: list[tuple[AnalysisTask, str]] = []
        for tid, cid in pairs:
            task = tasks_by_id.get(tid)
            if task is None:
                raise ValueError(f"analysis task {tid} does not exist")
            resolved.append((task, cid))
        resolved.sort(key=lambda item: (int(item[0].id), item[1]))
        return resolved

    stmt = (
        select(AnalysisTask, Conversation.title)
        .outerjoin(Conversation, Conversation.id == AnalysisTask.conversation_id)
        .order_by(AnalysisTask.id.asc())
    )
    if task_ids:
        stmt = stmt.where(AnalysisTask.id.in_(sorted(set(task_ids))))
    if since is not None:
        stmt = stmt.where(AnalysisTask.created_at >= since)

    resolved_from_titles: list[tuple[AnalysisTask, str]] = []
    for task, title in db.execute(stmt).all():
        cid = parse_case_id_from_title(title)
        if cid is not None:
            resolved_from_titles.append((task, cid))
    return resolved_from_titles


def _summarize_rescore(
    records: Sequence[dict[str, Any]],
    *,
    skipped: Sequence[dict[str, Any]],
    event_mismatches: Sequence[dict[str, Any]],
    has_events: bool,
) -> dict[str, Any]:
    pending = [r for r in records if r["group"] == "pending_judge"]
    scored = [r for r in records if r["group"] != "pending_judge"]
    old_passed = sum(bool(r["old_passed"]) for r in scored)
    new_passed = sum(bool(r["new_passed"]) for r in scored)
    failed_to_passed = sum(
        (not r["old_passed"]) and bool(r["new_passed"]) for r in scored
    )
    passed_to_failed = sum(
        bool(r["old_passed"]) and (not r["new_passed"]) for r in scored
    )

    by_group: dict[str, dict[str, int]] = defaultdict(
        lambda: {"cases": 0, "old_passed": 0, "new_passed": 0, "delta": 0}
    )
    by_split: dict[str, dict[str, int]] = defaultdict(
        lambda: {"cases": 0, "old_passed": 0, "new_passed": 0, "delta": 0}
    )
    for row in scored:
        for bucket in (by_group[row["group"]], by_split[row["split"]]):
            bucket["cases"] += 1
            bucket["old_passed"] += int(bool(row["old_passed"]))
            bucket["new_passed"] += int(bool(row["new_passed"]))
            bucket["delta"] = bucket["new_passed"] - bucket["old_passed"]

    summary: dict[str, Any] = {
        "total_cases": len(records),
        "scored_cases": len(scored),
        "pending_judge_cases": len(pending),
        "skipped_cases": len(skipped),
        "reused_event_cases": sum(
            r.get("score_source") == _REUSED_EVENT_SCORE_SOURCE for r in records
        ),
        "old_passed": old_passed,
        "new_passed": new_passed,
        "delta": new_passed - old_passed,
        "failed_to_passed": failed_to_passed,
        "passed_to_failed": passed_to_failed,
        "by_group": dict(sorted(by_group.items())),
        "by_split": dict(sorted(by_split.items())),
    }
    if has_events:
        summary["event_passed"] = sum(bool(r.get("event_passed")) for r in scored)
        summary["event_mismatch_cases"] = len(event_mismatches)
    else:
        summary["note"] = _NO_EVENTS_NOTE
    return summary


def rescore_tasks(
    db: Session,
    *,
    cases_path: Path,
    events: Sequence[ScoreboardEventResult] | None = None,
    pairs: Sequence[tuple[int, str]] | None = None,
    task_ids: Sequence[int] | None = None,
    since: datetime | None = None,
    limit: int | None = None,
    split_filter: str | None = None,
    enforce_readonly_tx: bool = True,
) -> dict[str, Any]:
    """Read persisted tasks in a read-only transaction and compare old vs A1 scores."""
    if events is not None and (pairs or task_ids or since is not None):
        raise ValueError("events cannot be combined with pairs, task_ids, or since")
    if enforce_readonly_tx:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

    resolved_cases_path = resolve_cases_path(cases_path)
    cases_by_id = load_cases_by_id(resolved_cases_path)
    has_events = events is not None

    work_items: list[
        tuple[EvaluationCase, str, AnalysisTask | None, ScoreboardEventResult | None]
    ] = []
    if events is not None:
        requested_ids = sorted(
            {item.task_id for item in events if item.task_id is not None}
        )
        tasks_by_id = (
            {
                task.id: task
                for task in db.scalars(
                    select(AnalysisTask).where(AnalysisTask.id.in_(requested_ids))
                )
            }
            if requested_ids
            else {}
        )
        for item in events:
            entry = cases_by_id.get(item.case_id)
            if entry is None:
                raise KeyError(
                    f"case_id {item.case_id!r} not found in {resolved_cases_path.name}"
                )
            case, group = entry
            if (
                split_filter in {"development", "heldout"}
                and case.split != split_filter
            ):
                continue
            if item.task_id is None:
                work_items.append((case, group, None, item))
            else:
                task = tasks_by_id.get(item.task_id)
                if task is None:
                    raise ValueError(f"analysis task {item.task_id} does not exist")
                work_items.append((case, group, task, item))
    else:
        targets = _resolve_target_pairs(db, pairs=pairs, task_ids=task_ids, since=since)
        for task, case_id in targets:
            entry = cases_by_id.get(case_id)
            if entry is None:
                raise KeyError(
                    f"case_id {case_id!r} not found in {resolved_cases_path.name}"
                )
            case, group = entry
            if (
                split_filter in {"development", "heldout"}
                and case.split != split_filter
            ):
                continue
            work_items.append((case, group, task, None))

    if limit is not None:
        work_items = work_items[:limit]

    records: list[dict[str, Any]] = []
    flipped: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    event_mismatches: list[dict[str, Any]] = []

    for case, group, task, event_item in work_items:
        if task is None:
            assert event_item is not None
            record: dict[str, Any] = {
                "task_id": None,
                "case_id": case.case_id,
                "split": case.split,
                "group": group,
                "task_status": event_item.status,
                "expected_outcome": case.expected_outcome,
                "actual_outcome": None,
                "checked_evidence_sources": [],
                "old_passed": event_item.passed,
                "new_passed": event_item.passed,
                "old_violations": list(event_item.violations),
                "new_violations": list(event_item.violations),
                "event_passed": event_item.passed,
                "score_source": _REUSED_EVENT_SCORE_SOURCE,
            }
            records.append(record)
            continue

        _reset_tenant_scope(db, task.company_id)
        timed_out = bool(event_item.timed_out) if event_item is not None else False
        event_passed = event_item.passed if event_item is not None else None
        include_draft = case.allow_human_review is not None

        if timed_out or task.status == "cancelled":
            old_passed = False
            new_passed = False
            old_violations: list[str] = []
            new_violations: list[str] = []
            checked_sources: list[str] = []
            actual_outcome: str | None = (
                "cancelled" if task.status == "cancelled" else None
            )
            score_source = "超时或取消"
        elif task.status == "awaiting_review" and not include_draft:
            old_passed = False
            new_passed = False
            old_violations = []
            new_violations = []
            checked_sources = []
            actual_outcome = None
            score_source = "待人工审核"
        elif task.status not in _EVALUABLE_TASK_STATUSES:
            skipped_entry: dict[str, Any] = {
                "task_id": task.id,
                "case_id": case.case_id,
                "split": case.split,
                "group": group,
                "task_status": task.status,
            }
            if event_passed is not None:
                skipped_entry["event_passed"] = event_passed
            skipped.append(skipped_entry)
            continue
        else:
            observation = observation_from_persisted_task(
                db,
                case_id=case.case_id,
                task_id=task.id,
                approved_answer=_approved_answer if include_draft else None,
            )
            old_result = evaluate_case_legacy(case, observation)
            new_result = evaluate_case(case, observation)
            old_passed = old_result.passed
            new_passed = new_result.passed
            old_violations = sorted(old_result.violations)
            new_violations = sorted(new_result.violations)
            checked_sources = list(observation.checked_evidence_sources)
            actual_outcome = observation.actual_outcome
            score_source = "重判"

        record = {
            "task_id": task.id,
            "case_id": case.case_id,
            "split": case.split,
            "group": group,
            "task_status": task.status,
            "expected_outcome": case.expected_outcome,
            "actual_outcome": actual_outcome,
            "checked_evidence_sources": checked_sources,
            "old_passed": old_passed,
            "new_passed": new_passed,
            "old_violations": old_violations,
            "new_violations": new_violations,
            "score_source": score_source,
        }
        if event_passed is not None:
            record["event_passed"] = event_passed
        records.append(record)

        if event_passed is not None and bool(old_passed) != bool(event_passed):
            event_mismatches.append(
                {
                    "task_id": task.id,
                    "case_id": case.case_id,
                    "split": case.split,
                    "group": group,
                    "task_status": task.status,
                    "event_passed": event_passed,
                    "old_passed": old_passed,
                    "old_violations": old_violations,
                }
            )

        if group != "pending_judge" and old_passed != new_passed:
            flipped.append(
                {
                    **record,
                    "direction": (
                        "failed_to_passed" if new_passed else "passed_to_failed"
                    ),
                    "resolved_violations": sorted(
                        set(old_violations) - set(new_violations)
                    ),
                    "added_violations": sorted(
                        set(new_violations) - set(old_violations)
                    ),
                }
            )

    _reset_tenant_scope(db, None)
    return {
        "cases_file": resolved_cases_path.name,
        "includes_taskless_cases": has_events,
        "note": None if has_events else _NO_EVENTS_NOTE,
        "summary": _summarize_rescore(
            records,
            skipped=skipped,
            event_mismatches=event_mismatches,
            has_events=has_events,
        ),
        "flipped": flipped,
        "skipped": skipped,
        "event_mismatches": event_mismatches,
        "records": records,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline read-only scoreboard rescorer (pre-A1 vs A1)"
    )
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument(
        "--pair",
        type=parse_task_case_pair,
        action="append",
        dest="pairs",
        default=[],
        help="TASK_ID:CASE_ID pair (may be passed multiple times)",
    )
    parser.add_argument(
        "--events",
        type=Path,
        default=None,
        help="scoreboard events .jsonl containing result task_id, case_id, and passed",
    )
    parser.add_argument("--task-id", type=int, action="append", dest="task_ids")
    parser.add_argument("--since", type=str, default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--split", choices=("development", "heldout", "all"), default=None
    )
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.events is not None and (
        args.pairs or args.task_ids or args.since is not None
    ):
        parser.error("--events cannot be combined with --pair, --task-id, or --since")

    events = load_event_results(args.events) if args.events is not None else None
    since_dt = datetime.fromisoformat(args.since) if args.since else None

    with SessionLocal() as db:
        result = rescore_tasks(
            db,
            cases_path=args.cases,
            events=events,
            pairs=args.pairs or None,
            task_ids=args.task_ids,
            since=since_dt,
            limit=args.limit,
            split_filter=args.split,
            enforce_readonly_tx=True,
        )

    rendered = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8", newline="\n")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
