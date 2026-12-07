"""Integration tests for P0 evaluation DatasetRun and EvalScore tables."""

from decimal import Decimal

import pytest
from app.modules.evaluation.models import DatasetRun
from app.modules.evaluation.store import (
    EvalScoreInput,
    create_dataset_run,
    finish_dataset_run,
    get_dataset_run_by_run_id,
    list_eval_scores,
    record_eval_scores,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session


def test_dataset_run_and_eval_scores_roundtrip_and_cascade(
    db_session: Session,
) -> None:
    run = create_dataset_run(
        db_session,
        run_id="p0-test-run-001",
        dataset_name="evaluation_scoreboard/business_gold_v9.json",
        dataset_version="9.0",
        dataset_sha256="a" * 64,
        git_commit="2193694",
        git_dirty=False,
        trace_id="trace-run-001",
    )
    assert run.id is not None
    assert run.status == "running"

    recorded = record_eval_scores(
        db_session,
        dataset_run_id=run.id,
        scores=[
            EvalScoreInput(
                case_id="case-1",
                split="development",
                group_name="data_only",
                task_id=101,
                trace_id="trace-case-1",
                score_name="passed",
                score_value=1.0,
                passed=True,
                source="deterministic",
                details_json={"violations": []},
            ),
            EvalScoreInput(
                case_id="case-2",
                split="heldout",
                group_name="knowledge_only",
                task_id=102,
                trace_id="trace-case-2",
                score_name="llm_judge",
                score_value=0.0,
                passed=False,
                source="llm_judge",
                details_json={"reason": "missing qualification"},
            ),
        ],
    )
    assert len(recorded) == 2

    finished = finish_dataset_run(
        db_session,
        dataset_run_id=run.id,
        status="completed",
        total_cases=2,
        passed_cases=1,
        total_cost=Decimal("0.004500"),
        summary_json={"rate": 0.5, "awaiting_review_rate": 0.0},
    )
    assert finished.status == "completed"
    assert finished.finished_at is not None
    assert finished.total_cost == Decimal("0.004500")

    fetched = get_dataset_run_by_run_id(db_session, run_id="p0-test-run-001")
    assert fetched is not None
    assert fetched.id == run.id
    assert fetched.summary_json["awaiting_review_rate"] == 0.0

    scores = list_eval_scores(db_session, dataset_run_id=run.id)
    assert [item.case_id for item in scores] == ["case-1", "case-2"]
    assert [item.source for item in scores] == ["deterministic", "llm_judge"]

    db_session.delete(fetched)
    db_session.flush()
    assert list_eval_scores(db_session, dataset_run_id=run.id) == []


def test_eval_tables_enforce_unique_run_id_and_check_constraints(
    db_session: Session,
) -> None:
    run = create_dataset_run(
        db_session,
        run_id="p0-unique-run",
        dataset_name="business_gold_v9.json",
        dataset_version="9.0",
        dataset_sha256="b" * 64,
        git_commit="2193694",
    )

    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(
                DatasetRun(
                    run_id="p0-unique-run",
                    dataset_name="dup",
                    dataset_version="9.0",
                    dataset_sha256="c" * 64,
                    git_commit="2193694",
                )
            )
            db_session.flush()

    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            record_eval_scores(
                db_session,
                dataset_run_id=run.id,
                scores=[
                    EvalScoreInput(
                        case_id="bad-source",
                        split="development",
                        group_name="data_only",
                        score_name="passed",
                        score_value=1.0,
                        source="invalid",  # type: ignore[arg-type]
                    )
                ],
            )
