"""W4-3: an owner sets the caps, everyone else sees only their own spend."""

from decimal import Decimal
from uuid import uuid4

import pytest
from app.core.settings import get_settings
from app.db.clock import database_now
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from tests.integration.organizations.test_companies import (
    _add_member,
    _as,
    _bootstrap_company,
)

pytestmark = pytest.mark.usefixtures("platform_admin")


@pytest.fixture
def switched_on(monkeypatch):
    monkeypatch.setenv("MODEL_SPEND_LAYERS_ENABLED", "true")
    monkeypatch.setenv("COMPANY_MONTHLY_MODEL_MAX_COST", "50")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _spent(db, company_id: int, user_id: int, *costs: str) -> None:
    """One task; each cost is paid by an execution of its own."""
    task = AnalysisTask(user_id=user_id, company_id=company_id, question="额度")
    db.add(task)
    db.flush()
    for cost in costs:
        attempt = TaskExecutionAttempt(
            task_id=task.id,
            execution_id=str(uuid4()),
            lease_expires_at=database_now(db),
        )
        db.add(attempt)
        db.flush()
        db.add(
            ModelCallRecord(
                task_id=task.id,
                execution_attempt_id=attempt.id,
                node_name="planner",
                provider="deepseek",
                model_name="m",
                billing_status="settled",
                cost=Decimal(cost),
                result_category="success",
            )
        )
    db.commit()


def test_the_owner_sets_caps_and_a_member_sees_only_their_own(
    client, db_session, test_user, switched_on
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    analyst = _add_member(db_session, company_id, "spend-analyst", "analyst")
    admin = _add_member(db_session, company_id, "spend-admin", "admin")
    _spent(db_session, company_id, analyst.user_id, "1.25", "3")  # 3: a rerun
    other = Company(name=f"other-{uuid4().hex}")
    db_session.add(other)
    db_session.flush()
    stranger = _add_member(db_session, other.id, "spend-elsewhere", "analyst")
    _spent(db_session, other.id, stranger.user_id, "9")  # never in Acme's numbers

    saved = client.patch("/company/model-caps", json={"company": "20", "member": "5"})
    assert saved.status_code == 200
    one = client.put(f"/company/members/{analyst.id}/model-cap", json={"cap": "2.5"})
    assert one.status_code == 200
    company = client.get("/company/model-spend").json()["company"]
    assert Decimal(company["spent"]) == Decimal("4.25")
    assert [Decimal(company[k]) for k in ("cap", "highest_cap", "member_cap")] == [
        20,
        50,
        5,
    ]
    row = next(m for m in company["members"] if m["member_id"] == analyst.id)
    assert (Decimal(row["spent"]), Decimal(row["cap"])) == (
        Decimal("1.25"),
        Decimal("2.5"),
    )

    try:
        for member, spent, cap in ((analyst, "1.25", "2.5"), (admin, "0", "5")):
            _as(db_session.get(User, member.user_id))
            mine = client.get("/company/model-spend").json()
            assert mine["company"] is None
            assert Decimal(mine["spent"]) == Decimal(spent)
            assert Decimal(mine["cap"]) == Decimal(cap)
            url = f"/company/members/{member.id}/model-cap"
            assert client.put(url, json={"cap": None}).status_code == 403
            caps = {"company": None, "member": None}
            assert client.patch("/company/model-caps", json=caps).status_code == 403
    finally:
        _as(test_user)


def test_a_cap_stays_under_the_one_above_and_null_removes_it(
    client, db_session, switched_on
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    analyst = _add_member(db_session, company_id, "cap-analyst", "analyst")
    for company, member in (("50.01", None), ("20", "20.01"), ("-1", None)):
        caps = {"company": company, "member": member}
        assert client.patch("/company/model-caps", json=caps).status_code == 422
    # A field left out keeps its cap, and still bounds the other one.
    for caps, status in (
        ({"company": "20"}, 200),
        ({"member": "20.01"}, 422),
        ({"member": "5"}, 200),
        ({"company": "4"}, 422),
    ):
        assert client.patch("/company/model-caps", json=caps).status_code == status
    company = client.get("/company/model-spend").json()["company"]
    assert (Decimal(company["own_cap"]), Decimal(company["member_cap"])) == (20, 5)
    url = f"/company/members/{analyst.id}/model-cap"
    assert client.put(url, json={}).status_code == 422
    assert client.put(url, json={"cap": "20.01"}).status_code == 422
    assert client.put(url, json={"cap": "0"}).status_code == 200
    assert client.put(url, json={"cap": None}).status_code == 200
    db_session.refresh(analyst)
    assert analyst.monthly_model_max_cost is None


def test_another_companys_member_is_not_found(client, db_session, switched_on) -> None:
    _bootstrap_company(client, "Acme")
    other = Company(name=f"other-{uuid4().hex}")
    db_session.add(other)
    db_session.flush()
    stranger = _add_member(db_session, other.id, "spend-stranger", "analyst")
    refused = client.put(f"/company/members/{stranger.id}/model-cap", json={"cap": "1"})
    assert refused.status_code == 404
    db_session.expire_all()
    saved = db_session.get(CompanyMember, stranger.id)
    assert saved is not None and saved.monthly_model_max_cost is None


def test_switched_off_nothing_is_shown_or_saved(client, db_session) -> None:
    _bootstrap_company(client, "Acme")
    spend = client.get("/company/model-spend").json()
    assert (spend["enabled"], spend["company"]) == (False, None)
    caps = {"company": "1", "member": None}
    assert client.patch("/company/model-caps", json=caps).status_code == 409
