"""M7c: state extraction has its own allowance; the answer path keeps max_calls."""

from uuid import uuid4

import app.modules.workflow.repository as workflow_repository
import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.exceptions import RetryableModelError
from app.core.settings import get_settings
from app.db.session import SessionLocal
from app.modules.conversations.state import STATE_SNAPSHOT_KEY
from app.modules.identity.models import User
from app.modules.runtime.context.policies.review import (
    SEMANTIC_REVIEW_MAX_CALLS,
    SEMANTIC_REVIEW_NODE,
)
from app.modules.runtime.context.policies.state_extract import STATE_EXTRACT
from app.modules.runtime.context.policies.summary import SUMMARY
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    model_node_scope,
    reserve_model_call,
    retry_round_fits,
)
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.repository import create_task
from app.modules.workflow.tasks import process_analysis_task
from tests.integration.workflow.test_tasks import _delete_created_records

BASE = {
    "max_calls": 2,
    "max_calls_per_node": 2,
    "max_repairs": 0,
    "max_total_tokens": 10000,
    "max_cost": "0.11",
}
# Every new task freezes the semantic review allowance (P1).
NEW_TASK = {**BASE, "semantic_review_max_calls": SEMANTIC_REVIEW_MAX_CALLS}


def test_only_a_task_with_a_frozen_state_gets_the_allowance(
    db_session, test_user, monkeypatch
) -> None:
    settings = get_settings().model_copy(
        update={
            "analysis_task_model_max_calls": 2,
            "analysis_task_model_max_calls_per_node": 2,
            "analysis_task_model_max_repairs": 0,
            "analysis_task_model_max_total_tokens": 10000,
            "analysis_task_model_max_cost": "0.11",
        }
    )
    monkeypatch.setattr(workflow_repository, "get_settings", lambda: settings)

    plain = create_task(db_session, user_id=test_user.id, question="无状态")
    frozen = create_task(
        db_session,
        user_id=test_user.id,
        question="有状态",
        context_snapshot={STATE_SNAPSHOT_KEY: {"state": {}, "version": 0}},
    )

    assert plain.model_budget_snapshot == NEW_TASK
    assert frozen.model_budget_snapshot == {
        **NEW_TASK,
        "state_extract_max_calls": 1,
        "max_total_tokens": 10000
        + STATE_EXTRACT.budget_tokens
        + settings.llm_max_output_tokens,
    }

    # C9: with summaries on, only a conversation's task gets that allowance.
    settings.conversation_summary_mode = "shadow"
    plain = create_task(db_session, user_id=test_user.id, question="无会话")
    conversation = create_task(
        db_session, user_id=test_user.id, question="有会话", context_snapshot={}
    )

    assert plain.model_budget_snapshot == NEW_TASK
    assert conversation.model_budget_snapshot == {
        **NEW_TASK,
        "summary_max_calls": 1,
        "max_total_tokens": 10000
        + SUMMARY.budget_tokens
        + settings.llm_max_output_tokens,
    }


def test_a_task_freezes_the_tier_models_only_when_set(
    db_session, test_user, monkeypatch
) -> None:
    settings = get_settings().model_copy()
    monkeypatch.setattr(workflow_repository, "get_settings", lambda: settings)

    plain = create_task(db_session, user_id=test_user.id, question="不分档")
    settings.llm_small_model = "minimax:MiniMax-M3.1-Flash"
    tiered = create_task(db_session, user_id=test_user.id, question="分档")
    settings.llm_small_model = ""

    assert "tier_models" not in plain.model_policy_snapshot
    assert tiered.model_policy_snapshot == {
        **plain.model_policy_snapshot,
        "tier_models": {"small": "minimax:MiniMax-M3.1-Flash"},
    }


def _reserve(node: str, outcomes: list) -> None:
    with model_node_scope(node):
        try:
            reserve_model_call(
                provider="deepseek",
                model_name="budget-test-model",
                estimated_prompt_tokens=1,
                reserved_completion_tokens=1,
            )
            outcomes.append((node, "ok"))
        except ModelBudgetExceeded as error:
            outcomes.append((node, str(error)))


@pytest.mark.parametrize(
    "budget, expected",
    [
        (
            {**BASE, "state_extract_max_calls": 1},
            ["ok", "state extraction budget exhausted", "ok", "ok"],
        ),
        # A task created without the allowance never extracts.
        (BASE, ["state extraction budget exhausted"] * 2 + ["ok", "ok"]),
        (
            {**BASE, "state_extract_max_calls": 1, "summary_max_calls": 1},
            ["ok", "state extraction budget exhausted", "ok", "ok"],
        ),
    ],
)
def test_extraction_spends_its_own_allowance_not_the_answer_calls(
    monkeypatch, budget, expected
) -> None:
    outcomes: list = []
    summary_calls = 1 if "summary_max_calls" in budget else 0

    def run_analysis(*args, **kwargs):
        # A summary call, spent from its own allowance, takes no answer call.
        for _ in range(summary_calls):
            _reserve(SUMMARY.node, outcomes)
        _reserve(STATE_EXTRACT.node, outcomes)
        _reserve(STATE_EXTRACT.node, outcomes)
        _reserve("planner", outcomes)
        _reserve("planner", outcomes)
        _reserve("reviewer", outcomes)
        raise RetryableModelError("stop after the reservations")

    monkeypatch.setattr(analysis_tasks, "run_analysis", run_analysis)
    db = SessionLocal()
    task_id: int | None = None
    user_id: int | None = None
    try:
        suffix = uuid4().hex
        user = User(name=f"extract-user-{suffix}", api_key=f"extract-key-{suffix}")
        db.add(user)
        db.commit()
        user_id = user.id
        task = AnalysisTask(
            user_id=user_id,
            question="抽取额度",
            status="queued",
            stage="queued",
            model_budget_snapshot=budget,
        )
        db.add(task)
        db.commit()
        task_id = task.id

        with pytest.raises(analysis_tasks.RetryableAnalysisTaskError):
            process_analysis_task.run(task_id=task_id)

        # max_calls is 2: the answer path gets both even after an extraction.
        assert [result for _, result in outcomes] == [
            *["ok"] * summary_calls,
            *expected,
            "model call budget exhausted",
        ]
    finally:
        _delete_created_records(db, task_id, user_id)


def _run_reservations(
    monkeypatch, budget: dict, nodes: list[str | tuple[dict[str, int], int]]
) -> list[str]:
    outcomes: list = []

    def run_analysis(*args, **kwargs):
        for node in nodes:
            if isinstance(node, tuple):  # a budget check, not a reservation
                calls, tokens = node
                outcomes.append(("fit", f"fits={retry_round_fits(calls, tokens)}"))
            else:
                _reserve(node, outcomes)
        raise RetryableModelError("stop after the reservations")

    monkeypatch.setattr(analysis_tasks, "run_analysis", run_analysis)
    db = SessionLocal()
    task_id: int | None = None
    user_id: int | None = None
    try:
        suffix = uuid4().hex
        user = User(name=f"review-user-{suffix}", api_key=f"review-key-{suffix}")
        db.add(user)
        db.commit()
        user_id = user.id
        task = AnalysisTask(
            user_id=user_id,
            question="复核额度",
            status="queued",
            stage="queued",
            model_budget_snapshot=budget,
        )
        db.add(task)
        db.commit()
        task_id = task.id
        with pytest.raises(analysis_tasks.RetryableAnalysisTaskError):
            process_analysis_task.run(task_id=task_id)
        return [result for _, result in outcomes]
    finally:
        _delete_created_records(db, task_id, user_id)


@pytest.mark.parametrize(
    "budget, expected",
    [
        # P1: reviews spend their own allowance; the answer path keeps both calls.
        (
            {**BASE, "semantic_review_max_calls": 1},
            ["ok", "semantic review budget exhausted", "ok", "ok"],
        ),
        # A task frozen before the allowance: reviews still count in max_calls.
        (BASE, ["ok", "ok"] + ["model call budget exhausted"] * 2),
    ],
)
def test_semantic_review_spends_its_own_allowance(
    monkeypatch, budget, expected
) -> None:
    outcomes = _run_reservations(
        monkeypatch,
        budget,
        [SEMANTIC_REVIEW_NODE, SEMANTIC_REVIEW_NODE, "planner", "data"],
    )
    assert outcomes == expected


def test_spent_review_allowance_refuses_rather_than_skips(monkeypatch) -> None:
    # Once spent, a review is refused (fail closed); it is never waved through.
    outcomes = _run_reservations(
        monkeypatch,
        {**BASE, "semantic_review_max_calls": 1},
        [SEMANTIC_REVIEW_NODE, SEMANTIC_REVIEW_NODE],
    )
    assert outcomes == ["ok", "semantic review budget exhausted"]


def test_review_tokens_still_count_against_the_task_ceiling(monkeypatch) -> None:
    # Own calls, shared tokens: _reserve asks for 2 tokens per call.
    outcomes = _run_reservations(
        monkeypatch,
        {**BASE, "max_total_tokens": 4, "semantic_review_max_calls": 3},
        [SEMANTIC_REVIEW_NODE, SEMANTIC_REVIEW_NODE, "planner"],
    )
    assert outcomes == ["ok", "ok", "model token budget exhausted"]


def test_retry_fit_checks_each_node_cap_and_the_task_total(monkeypatch) -> None:
    budget = {**BASE, "max_calls": 4, "max_calls_per_node": 2}
    outcomes = _run_reservations(
        monkeypatch,
        budget,
        [
            ({"data": 2, "reviewer": 1}, 0),  # fresh task: fits
            "data",
            ({"data": 2}, 0),  # data would reach 3 > its cap of 2
            ({"data": 1, "reviewer": 1}, 0),  # 1 + 2 = 3 answer calls <= 4
            "reviewer",
            ({"planner": 1, "reviewer": 1}, 0),  # 2 + 2 = 4 <= 4, reviewer 2 <= 2
            ({"planner": 1, "data": 1, "reviewer": 1}, 0),  # 2 + 3 = 5 > 4
        ],
    )
    assert outcomes == [
        "fits=True",
        "ok",
        "fits=False",
        "fits=True",
        "ok",
        "fits=True",
        "fits=False",
    ]


def test_retry_fit_refuses_a_round_the_tokens_cannot_pay(monkeypatch) -> None:
    # Calls are plentiful; only the token ceiling (10000) decides.  Each
    # reservation books 2 tokens.
    budget = {**BASE, "max_calls": 10, "max_calls_per_node": 10}
    outcomes = _run_reservations(
        monkeypatch,
        budget,
        [
            ({"planner": 1}, 10000),  # 0 + 10000 <= 10000
            "planner",
            ({"planner": 1}, 9998),  # 2 + 9998 <= 10000
            ({"planner": 1}, 9999),  # calls fit, tokens do not
        ],
    )
    assert outcomes == ["fits=True", "ok", "fits=True", "fits=False"]
