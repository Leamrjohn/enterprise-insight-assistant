"""Persistence helpers for evaluation DatasetRun and EvalScore records."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from app.modules.evaluation.models import DatasetRun, EvalScore
from sqlalchemy import select
from sqlalchemy.orm import Session

ScoreSource = Literal["deterministic", "llm_judge", "human"]
RunStatus = Literal["running", "completed", "failed"]


@dataclass(frozen=True)
class EvalScoreInput:
    case_id: str
    split: Literal["development", "heldout"]
    group_name: str
    score_name: str
    score_value: float
    passed: bool | None = None
    source: ScoreSource = "deterministic"
    task_id: int | None = None
    trace_id: str | None = None
    details_json: dict[str, Any] = field(default_factory=dict)


def create_dataset_run(
    db: Session,
    *,
    run_id: str,
    dataset_name: str,
    dataset_version: str,
    dataset_sha256: str,
    git_commit: str,
    git_dirty: bool = False,
    trace_id: str | None = None,
) -> DatasetRun:
    run = DatasetRun(
        run_id=run_id,
        dataset_name=dataset_name,
        dataset_version=dataset_version,
        dataset_sha256=dataset_sha256,
        git_commit=git_commit,
        git_dirty=git_dirty,
        trace_id=trace_id,
        status="running",
    )
    db.add(run)
    db.flush()
    return run


def record_eval_scores(
    db: Session,
    *,
    dataset_run_id: int,
    scores: Iterable[EvalScoreInput],
) -> list[EvalScore]:
    rows = [
        EvalScore(
            dataset_run_id=dataset_run_id,
            case_id=item.case_id,
            split=item.split,
            group_name=item.group_name,
            task_id=item.task_id,
            trace_id=item.trace_id,
            score_name=item.score_name,
            score_value=float(item.score_value),
            passed=item.passed,
            source=item.source,
            details_json=dict(item.details_json),
        )
        for item in scores
    ]
    db.add_all(rows)
    db.flush()
    return rows


def finish_dataset_run(
    db: Session,
    *,
    dataset_run_id: int,
    status: RunStatus,
    total_cases: int,
    passed_cases: int,
    total_cost: Decimal | None,
    summary_json: dict[str, Any],
    finished_at: datetime | None = None,
) -> DatasetRun:
    run = db.get(DatasetRun, dataset_run_id)
    if run is None:
        raise ValueError(f"dataset run not found: {dataset_run_id}")
    run.status = status
    run.total_cases = total_cases
    run.passed_cases = passed_cases
    run.total_cost = total_cost
    run.summary_json = dict(summary_json)
    run.finished_at = finished_at or datetime.now(timezone.utc)
    db.flush()
    return run


def get_dataset_run_by_run_id(db: Session, *, run_id: str) -> DatasetRun | None:
    return db.scalar(select(DatasetRun).where(DatasetRun.run_id == run_id))


def list_eval_scores(db: Session, *, dataset_run_id: int) -> list[EvalScore]:
    return list(
        db.scalars(
            select(EvalScore)
            .where(EvalScore.dataset_run_id == dataset_run_id)
            .order_by(EvalScore.id)
        )
    )
