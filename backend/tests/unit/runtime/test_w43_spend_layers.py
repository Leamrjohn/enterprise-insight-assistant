"""W4-3: the platform's, a company's own and its members' monthly caps (Postgres)."""

import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from app.core.config.catalog import EXAMPLE_VALUES
from app.core.settings import get_settings
from app.db.clock import database_now
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.runtime import model_governance
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    add_budget_segment,
    company_month_spend,
    model_call_scope,
    reserve_model_call,
)
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask

MODEL = "deepseek-v4-flash"
# One call here reserves 0.00063: 100 prompt and 500 completion tokens.


@pytest.fixture
def layers(monkeypatch):
    """Set the switch and the two deployment caps."""

    def configure(*, on=True, company="50", platform="1000000"):
        monkeypatch.setenv("MODEL_SPEND_LAYERS_ENABLED", str(on).lower())
        monkeypatch.setenv("COMPANY_MONTHLY_MODEL_MAX_COST", company)
        monkeypatch.setenv("PLATFORM_MONTHLY_MODEL_MAX_COST", platform)
        get_settings.cache_clear()

    configure()
    yield configure
    get_settings.cache_clear()


def _company(db, **caps) -> Company:
    company = Company(name=f"w43-{uuid4().hex}", **caps)
    db.add(company)
    db.flush()
    return company


def _member(db, company, cap=None) -> User:
    key = f"w43-{uuid4().hex}"
    user = User(name=key, api_key=key)
    db.add(user)
    db.flush()
    db.add(
        CompanyMember(
            company_id=company.id, user_id=user.id, monthly_model_max_cost=cap
        )
    )
    db.flush()
    return user


def _attempt(db, task) -> TaskExecutionAttempt:
    """A new execution of the task, which now owns it."""
    task.attempt_count = (task.attempt_count or 0) + 1
    attempt = TaskExecutionAttempt(
        task_id=task.id,
        execution_id=str(uuid4()),
        retry_number=task.attempt_count,
        lease_expires_at=database_now(db) + timedelta(minutes=2),
    )
    db.add(attempt)
    task.status = "running"
    task.active_execution_id = attempt.execution_id
    db.flush()
    return attempt


def _task(db, company, user) -> tuple[AnalysisTask, TaskExecutionAttempt]:
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="额度",
        status="queued",
        stage="queued",
        model_policy_snapshot={
            "model_pricing": {
                "version": EXAMPLE_VALUES["MODEL_PRICE_TABLE_VERSION"],
                "entries": json.loads(EXAMPLE_VALUES["MODEL_PRICE_TABLE"]),
            }
        },
        model_budget_snapshot={
            "max_calls": 10,
            "max_calls_per_node": 10,
            "max_total_tokens": 50000,
            "max_cost": "1",
            "max_repairs": 2,
        },
        model_budget_usage={},
    )
    db.add(task)
    db.flush()
    return task, _attempt(db, task)


def _spent(db, task, attempt, cost: str, *, when=None) -> None:
    db.add(
        ModelCallRecord(
            task_id=task.id,
            execution_attempt_id=attempt.id,
            node_name="planner",
            provider="deepseek",
            model_name=MODEL,
            billing_status="settled",
            cost=Decimal(cost),
            result_category="success",
            created_at=when or database_now(db),
        )
    )
    db.commit()


def _call(db, task, attempt, model=MODEL) -> None:
    with model_call_scope(db, task=task, attempt=attempt, node_name="planner"):
        reserve_model_call(
            provider="deepseek",
            model_name=model,
            estimated_prompt_tokens=100,
            reserved_completion_tokens=500,
        )


def test_switched_off_the_new_caps_do_nothing(db_session, layers) -> None:
    layers(on=False, platform="0.000001")
    company = _company(
        db_session, monthly_model_max_cost=0, member_monthly_model_max_cost=0
    )
    task, attempt = _task(db_session, company, _member(db_session, company, cap=0))
    _call(db_session, task, attempt)
    assert task.model_budget_usage["calls"] == 1


@pytest.mark.parametrize(
    ("own", "default", "refused"),
    [
        (None, None, False),
        ("0.05", None, True),
        (None, "0.05", True),
        ("1", "0.05", False),
        ("0.05", "1", True),
    ],
)
def test_a_members_own_cap_replaces_the_default(
    db_session, layers, own, default, refused
) -> None:
    company = _company(db_session, member_monthly_model_max_cost=default)
    task, attempt = _task(db_session, company, _member(db_session, company, cap=own))
    _spent(db_session, task, attempt, "0.0499")
    if refused:
        with pytest.raises(ModelBudgetExceeded, match="member monthly"):
            _call(db_session, task, attempt)
    else:
        _call(db_session, task, attempt)


def test_a_colleagues_spending_is_not_mine(db_session, layers) -> None:
    company = _company(db_session, member_monthly_model_max_cost="0.05")
    theirs = _task(db_session, company, _member(db_session, company))
    _spent(db_session, *theirs, "0.05")
    _call(db_session, *_task(db_session, company, _member(db_session, company)))
    with pytest.raises(ModelBudgetExceeded, match="member monthly"):
        _call(db_session, *theirs)


def test_the_systems_rerun_is_neither_counted_nor_held_back(db_session, layers) -> None:
    company = _company(db_session, member_monthly_model_max_cost="0.05")
    user = _member(db_session, company)
    task, first = _task(db_session, company, user)
    _spent(db_session, task, first, "0.0499")
    rerun = _attempt(db_session, task)
    _call(db_session, task, rerun)
    # Its 9 dollars are the company's, so 0.0499 is still all the member spent.
    _spent(db_session, task, rerun, "9")
    company.member_monthly_model_max_cost = Decimal("0.06")
    db_session.commit()
    _call(db_session, *_task(db_session, company, user))


def test_a_rerun_in_the_next_month_is_still_a_rerun(db_session, layers) -> None:
    company = _company(db_session, member_monthly_model_max_cost="0.05")
    user = _member(db_session, company)
    task, first = _task(db_session, company, user)
    last_month = database_now(db_session).replace(day=1) - timedelta(days=2)
    _spent(db_session, task, first, "0.01", when=last_month)
    rerun = _attempt(db_session, task)
    _spent(db_session, task, rerun, "9")
    _call(db_session, task, rerun)
    _call(db_session, *_task(db_session, company, user))


def test_a_rerun_of_an_execution_that_paid_nothing_counts(db_session, layers) -> None:
    company = _company(db_session, member_monthly_model_max_cost="0.05")
    task, first = _task(db_session, company, _member(db_session, company))
    _spent(db_session, task, first, "0")  # a 429 settles at 0
    rerun = _attempt(db_session, task)
    _spent(db_session, task, rerun, "0.0499")
    with pytest.raises(ModelBudgetExceeded, match="member monthly"):
        _call(db_session, task, rerun)


@pytest.mark.parametrize("layer", ["company", "member"])
def test_a_cap_of_zero_allows_no_call_at_all(db_session, layers, layer) -> None:
    company = _company(
        db_session, monthly_model_max_cost=0 if layer == "company" else None
    )
    user = _member(db_session, company, cap=0 if layer == "member" else None)
    task, first = _task(db_session, company, user)
    with pytest.raises(ModelBudgetExceeded, match=f"{layer} monthly"):
        _call(db_session, task, first, model="unpriced")
    _spent(db_session, task, first, "0.01")
    with pytest.raises(ModelBudgetExceeded, match=f"{layer} monthly"):
        _call(db_session, task, _attempt(db_session, task))


@pytest.mark.parametrize(("own", "overall"), [("0.05", "50"), ("100", "0.05")])
def test_a_companys_own_cap_only_tightens(db_session, layers, own, overall) -> None:
    layers(company=overall)
    company = _company(db_session, monthly_model_max_cost=own)
    task, attempt = _task(db_session, company, _member(db_session, company))
    _spent(db_session, task, attempt, "0.0499")
    with pytest.raises(ModelBudgetExceeded, match="company monthly"):
        _call(db_session, task, attempt)


@pytest.mark.parametrize("has_company", [True, False])
def test_the_platform_cap_adds_up_all_companies(
    db_session, layers, monkeypatch, has_company
) -> None:
    layers(platform="1000")
    other = _company(db_session)
    _spent(
        db_session, *_task(db_session, other, _member(db_session, other)), cost="1000"
    )
    company = _company(db_session)
    task, attempt = _task(db_session, company, _member(db_session, company))
    if not has_company:  # deleted since
        task.company_id = None
        db_session.commit()
    logged = Mock()
    monkeypatch.setattr(model_governance.logger, "warning", logged)
    # The company may read the error, so it does not say whose cap it was.
    with pytest.raises(ModelBudgetExceeded, match="^monthly model cost budget"):
        _call(db_session, task, attempt)
    message, *values = logged.call_args.args
    assert "the platform monthly cost cap" in message % tuple(values)
    # The refusal commits: the call that was not made must not be in the ledger.
    db_session.expire_all()
    assert not task.model_budget_usage.get("calls")
    assert db_session.query(ModelCallRecord).filter_by(task_id=task.id).count() == 0


def test_a_member_pays_for_the_first_execution_of_each_segment(
    db_session, layers
) -> None:
    # #341: an added segment was the member's request; a rerun inside it was not.
    company = _company(db_session, member_monthly_model_max_cost="0.50")
    user = _member(db_session, company)
    task, first = _task(db_session, company, user)
    task.model_budget_snapshot = {**task.model_budget_snapshot, "max_cost": "0.15"}
    _spent(db_session, task, first, "0.15")
    _spent(db_session, task, _attempt(db_session, task), "0.01")

    for paid in ("0.15", "0.05"):
        add_budget_segment(db_session, task=task)
        _spent(db_session, task, _attempt(db_session, task), paid)
        _spent(db_session, task, _attempt(db_session, task), "0.01")

    total, by_user = company_month_spend(db_session, company_id=company.id)
    assert total == Decimal("0.38")
    assert by_user == {user.id: Decimal("0.35")}


def test_the_member_cap_holds_back_an_added_segment(db_session, layers) -> None:
    company = _company(db_session)
    user = _member(db_session, company, cap="0.20")
    task, attempt = _task(db_session, company, user)
    task.model_budget_snapshot = {**task.model_budget_snapshot, "max_cost": "0.15"}
    _spent(db_session, task, attempt, "0.05")
    add_budget_segment(db_session, task=task)  # exactly 0.20
    _spent(db_session, task, _attempt(db_session, task), "0.1499")

    # Its first execution is held to the cap, unlike a system rerun of the task.
    with pytest.raises(ModelBudgetExceeded) as refused:
        _call(
            db_session,
            task,
            db_session.query(TaskExecutionAttempt)
            .filter_by(execution_id=task.active_execution_id)
            .one(),
        )
    assert refused.value.layer == "member"

    before = task.model_budget_snapshot
    with pytest.raises(ModelBudgetExceeded) as refused:
        add_budget_segment(db_session, task=task)
    assert refused.value.layer == "member"
    assert task.model_budget_snapshot == before


def test_an_approval_lifts_the_member_cap_for_its_own_segment_only(
    db_session, layers
) -> None:
    company = _company(db_session)
    user = _member(db_session, company, cap="0.20")
    task, attempt = _task(db_session, company, user)
    task.model_budget_snapshot = {**task.model_budget_snapshot, "max_cost": "0.15"}
    _spent(db_session, task, attempt, "0.15")
    with pytest.raises(ModelBudgetExceeded, match="member monthly"):
        add_budget_segment(db_session, task=task)

    add_budget_segment(db_session, task=task, approval_id=7)
    approved = _attempt(db_session, task)
    _spent(db_session, task, approved, "0.10")
    _call(db_session, task, approved)
    # The member pays for it, and nothing else of theirs passes the cap.
    _, by_user = company_month_spend(db_session, company_id=company.id)
    assert by_user[user.id] > Decimal("0.25")
    with pytest.raises(ModelBudgetExceeded, match="member monthly"):
        _call(db_session, *_task(db_session, company, user))

    # The company's cap still holds, for its calls and for another approval.
    layers(company="0.25")
    with pytest.raises(ModelBudgetExceeded, match="company monthly"):
        _call(db_session, task, approved)
    before = task.model_budget_snapshot
    with pytest.raises(ModelBudgetExceeded, match="company monthly"):
        add_budget_segment(db_session, task=task, approval_id=8)
    assert task.model_budget_snapshot == before

    # The next segment does not inherit the approval.
    layers()
    with pytest.raises(ModelBudgetExceeded, match="member monthly"):
        add_budget_segment(db_session, task=task)
    company_member = db_session.query(CompanyMember).filter_by(user_id=user.id).one()
    company_member.monthly_model_max_cost = Decimal(1)
    add_budget_segment(db_session, task=task)
    company_member.monthly_model_max_cost = Decimal("0.20")
    db_session.commit()
    with pytest.raises(ModelBudgetExceeded, match="member monthly"):
        _call(db_session, task, _attempt(db_session, task))


def test_the_platform_cap_holds_back_an_added_segment(db_session, layers) -> None:
    layers(platform="0.000001")
    company = _company(db_session)
    task, _ = _task(db_session, company, _member(db_session, company))
    db_session.commit()
    with pytest.raises(ModelBudgetExceeded) as refused:
        add_budget_segment(db_session, task=task)
    assert refused.value.layer == "platform"
    db_session.expire_all()  # the refusal committed, but nothing of the segment
    assert "budget_extension" not in task.model_budget_snapshot
