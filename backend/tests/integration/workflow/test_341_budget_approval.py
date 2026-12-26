"""#341: a segment over the member's monthly cap waits for an admin or owner."""

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import app.modules.workflow.budget_approvals_api as approvals_api
import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.settings import get_settings
from app.db.clock import database_now
from app.main import app
from app.modules.identity.authentication import get_current_user
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.runtime.model_governance import BUDGET_EXTENSION_KEY
from app.modules.workflow import outbox_tasks
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from sqlalchemy import event
from tests.integration.conversations.test_conversation_state_snapshot import (
    _conversation,
)
from tests.integration.workflow.test_341_budget_extension import (
    BROKEN_OFF,
    DONE,
    Chat,
)

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")

SWITCHES = (
    "TASK_BUDGET_EXTENSION_ENABLED",
    "MODEL_SPEND_LAYERS_ENABLED",
    "TASK_BUDGET_APPROVAL_ENABLED",
)


class Capped(Chat):
    """A task that waits for budget, of an analyst whose own cap is spent."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.own = self.db.query(CompanyMember).filter_by(user_id=self.task.user_id)
        self.member.role = "analyst"
        self.member.monthly_model_max_cost = Decimal(0)
        self.asker = app.dependency_overrides[get_current_user]
        self.work(BROKEN_OFF)

    @property
    def member(self) -> CompanyMember:
        return self.own.one()

    def someone(self, role: str, company_id: int | None = None) -> User:
        key = f"341-{uuid4().hex}"
        user = User(name=key, api_key=key)
        self.db.add(user)
        self.db.flush()
        self.db.add(
            CompanyMember(
                company_id=company_id or self.member.company_id,
                user_id=user.id,
                role=role,
                status="approved",
            )
        )
        self.db.commit()
        return user

    def as_user(self, user: User | None, method: str, path: str = ""):
        """One request to the admins' page; None is the asker."""
        app.dependency_overrides[get_current_user] = (
            self.asker if user is None else lambda: user
        )
        try:
            return self.client.request(method, f"/budget-approvals{path}")
        finally:
            app.dependency_overrides[get_current_user] = self.asker
            self.db.expire_all()

    def ask(self) -> int:
        assert self.choose("extend") == 202
        return self.approval["id"]

    @property
    def approval(self) -> dict:
        return self.task.result_data[BUDGET_EXTENSION_KEY]["approval"]

    def expire(self) -> None:
        past = (database_now(self.db) - timedelta(seconds=1)).isoformat()
        result = self.task.result_data
        waiting = result[BUDGET_EXTENSION_KEY]
        self.task.result_data = {
            **result,
            BUDGET_EXTENSION_KEY: {
                **waiting,
                "approval": {**waiting["approval"], "expires_at": past},
            },
        }
        self.db.commit()

    def sweep(self) -> int:
        """Run the job; a savepoint left open here would undo it on a later rollback."""
        self.db.commit()
        ended = outbox_tasks.expire_budget_approvals()
        self.db.expire_all()
        return ended

    def audit_events(self) -> list[WorkflowEvent]:
        return (
            self.db.query(WorkflowEvent)
            .filter(
                WorkflowEvent.task_id == self.task_id,
                WorkflowEvent.event_type.like("budget_approval_%"),
            )
            .order_by(WorkflowEvent.id)
            .all()
        )

    def audit(self) -> list[tuple]:
        return [
            (e.status, e.details["actor_id"], e.company_id) for e in self.audit_events()
        ]

    def deliveries(self) -> int:
        return (
            self.db.query(AnalysisTaskOutboxEvent)
            .filter_by(task_id=self.task_id)
            .count()
        )


@pytest.fixture
def capped(client, db_session, test_user, monkeypatch):
    for switch in SWITCHES:
        monkeypatch.setenv(switch, "true")
    get_settings.cache_clear()
    monkeypatch.setattr(
        approvals_api, "publish_analysis_task_event", lambda db, *, event_id: True
    )
    conversation_id = _conversation(client, db_session, test_user, monkeypatch).id
    yield Capped(client, db_session, conversation_id, monkeypatch)
    monkeypatch.undo()
    get_settings.cache_clear()


def test_switched_off_the_member_cap_refuses_as_before(capped, monkeypatch) -> None:
    monkeypatch.setenv("TASK_BUDGET_APPROVAL_ENABLED", "false")
    get_settings.cache_clear()
    before = capped.task.result_data
    refused = capped.client.post(f"{capped.url}/extend-budget")
    assert refused.status_code == 409
    assert "你本月的模型额度" in refused.json()["message"]
    capped.db.expire_all()
    assert (capped.task.status, capped.task.result_data) == ("waiting_user", before)
    assert capped.audit() == []


def test_a_request_keeps_the_task_waiting_and_is_made_once(capped) -> None:
    budget = capped.task.model_budget_snapshot
    asked = capped.client.post(f"{capped.url}/extend-budget")
    assert asked.status_code == 202
    capped.db.expire_all()
    shown = asked.json()
    assert (shown["status"], shown["budget_wait"]["can_extend"]) == (
        "waiting_user",
        False,
    )
    assert shown["budget_wait"]["approval_expires_at"] is not None
    assert "已向公司管理员申请" in capped.message().content
    assert capped.choose("extend") == 409

    task, member = capped.task, capped.member
    assert (task.status, task.model_budget_snapshot) == ("waiting_user", budget)
    assert capped.deliveries() == 1  # only its creation
    assert capped.audit() == [("requested", task.user_id, member.company_id)]

    [listed] = capped.as_user(capped.someone("admin"), "GET").json()
    assert listed.keys() == {
        "id",
        "task_id",
        "user_name",
        "amount",
        "requested_at",
        "expires_at",
    }
    assert (listed["id"], listed["task_id"]) == (capped.approval["id"], task.id)
    assert Decimal(listed["amount"]) == Decimal(budget["max_cost"])


def test_the_companys_own_cap_makes_no_request(capped, monkeypatch) -> None:
    monkeypatch.setenv("COMPANY_MONTHLY_MODEL_MAX_COST", "0.01")
    get_settings.cache_clear()
    assert capped.choose("extend") == 409
    assert capped.audit() == []


@pytest.mark.parametrize("answer", ["approve", "reject"])
def test_only_this_companys_admins_and_owners_may_answer(capped, answer) -> None:
    request_id = capped.ask()
    path = f"/{request_id}/{answer}"
    for role in ("analyst", "viewer"):
        user = capped.someone(role)
        assert capped.as_user(user, "GET").status_code == 403
        assert capped.as_user(user, "POST", path).status_code == 403
    other = Company(name=f"341-{uuid4().hex}")
    capped.db.add(other)
    capped.db.flush()
    stranger = capped.someone("owner", other.id)
    assert capped.as_user(stranger, "GET").json() == []
    assert capped.as_user(stranger, "POST", path).status_code == 404

    # An admin may not pass the cap the owner set on them.
    capped.member.role = "admin"
    capped.db.commit()
    assert capped.as_user(None, "GET").json() == []
    assert capped.as_user(None, "POST", path).status_code == 403
    assert capped.task.status == "waiting_user"
    # An owner may: they set the caps.
    capped.member.role = "owner"
    capped.db.commit()
    assert capped.as_user(None, "POST", path).status_code < 300


def test_an_approved_segment_goes_on_and_the_next_one_asks_again(capped) -> None:
    admin = capped.someone("admin")
    asker_id = capped.task.user_id
    spent = capped.task.model_budget_snapshot["max_calls"]
    first = capped.ask()
    approved = capped.as_user(admin, "POST", f"/{first}/approve")
    assert (approved.status_code, approved.json()["status"]) == (202, "queued")
    for answer in ("approve", "reject"):  # a second answer changes nothing
        path = f"/{first}/{answer}"
        assert capped.as_user(admin, "POST", path).status_code == 404

    task = capped.task
    assert (task.user_id, task.result_data) == (asker_id, None)
    assert task.model_budget_snapshot["max_calls"] == 2 * spent
    assert task.model_budget_snapshot[BUDGET_EXTENSION_KEY]["approval_id"] == first
    assert capped.deliveries() == 2
    company_id = capped.member.company_id
    assert capped.audit() == [
        ("requested", asker_id, company_id),
        ("approved", admin.id, company_id),
    ]
    assert [e.details["request_id"] for e in capped.audit_events()] == [first, first]

    capped.work(BROKEN_OFF)
    assert capped.resumed[-1][0] == "smart_router_node"  # from the checkpoint
    second = capped.ask()
    assert second != first
    # A page left open since the first request does not answer the second.
    assert capped.as_user(admin, "POST", f"/{first}/approve").status_code == 404
    assert capped.as_user(admin, "POST", f"/{second}/approve").status_code == 202
    assert capped.work(DONE).status == "completed"


def test_no_approval_passes_the_companys_cap_or_the_askers_lost_rights(
    capped, monkeypatch
) -> None:
    admin = capped.someone("admin")
    budget = capped.task.model_budget_snapshot
    path = f"/{capped.ask()}/approve"

    def refused() -> str:
        answer = capped.as_user(admin, "POST", path)
        assert answer.status_code == 409
        # Still open, for another try or a no.
        assert capped.task.status == "waiting_user"
        assert capped.task.model_budget_snapshot == budget
        assert [step for step, *_ in capped.audit()] == ["requested"]
        return answer.json()["message"]

    monkeypatch.setenv("COMPANY_MONTHLY_MODEL_MAX_COST", "0.01")
    get_settings.cache_clear()
    assert "公司本月的模型额度不够" in refused()
    monkeypatch.setenv("COMPANY_MONTHLY_MODEL_MAX_COST", "50")
    monkeypatch.setenv("PLATFORM_MONTHLY_MODEL_MAX_COST", "0.01")
    get_settings.cache_clear()
    assert "平台" not in refused()
    monkeypatch.setenv("PLATFORM_MONTHLY_MODEL_MAX_COST", "200")
    monkeypatch.setenv("TASK_BUDGET_APPROVAL_ENABLED", "false")
    get_settings.cache_clear()
    refused()
    monkeypatch.setenv("TASK_BUDGET_APPROVAL_ENABLED", "true")
    get_settings.cache_clear()

    capped.member.role = "viewer"
    capped.db.commit()
    refused()
    capped.member.role = "analyst"
    capped.member.status = "disabled"
    capped.db.commit()
    refused()
    capped.member.status = "approved"
    capped.db.commit()
    assert capped.as_user(admin, "POST", path).status_code == 202


def test_the_askers_rights_are_read_under_a_lock(capped) -> None:
    # So a change of their role either waits for the approval or is seen by it.
    admin = capped.someone("admin")
    path = f"/{capped.ask()}/approve"
    locks: list[str] = []

    def note(_c, _cur, statement, *_rest) -> None:
        if "FOR SHARE" in statement or "FOR UPDATE" in statement:
            locks.append(statement)

    connection = capped.db.connection()
    event.listen(connection, "before_cursor_execute", note)
    try:
        assert capped.as_user(admin, "POST", path).status_code == 202
    finally:
        event.remove(connection, "before_cursor_execute", note)
    assert "company_members" in locks[0] and "FOR SHARE" in locks[0]
    assert any("analysis_tasks" in statement for statement in locks[1:])


def _ended_unfinished(capped, reason: str) -> None:
    task = capped.task
    assert (task.status, task.error_type) == ("incomplete", reason)
    # What it had found is not published either.
    assert (task.report, capped.message().status) == (None, "incomplete")
    assert capped.message().content == task.result_summary
    assert capped.deliveries() == 1 and len(capped.resumed) == 1  # no Worker ran
    assert capped.client.get(capped.url).json()["budget_wait"] is None
    assert [capped.choose(a) for a in ("extend", "decline")] == [409, 409]


def test_a_rejected_request_ends_the_task_unfinished(capped) -> None:
    admin = capped.someone("admin")
    request_id = capped.ask()
    rejected = capped.as_user(admin, "POST", f"/{request_id}/reject")
    assert (rejected.status_code, rejected.json()["status"]) == (200, "incomplete")
    _ended_unfinished(capped, "budget_approval_rejected")
    approve = f"/{request_id}/approve"
    assert capped.as_user(admin, "POST", approve).status_code == 404
    assert [step[:2] for step in capped.audit()] == [
        ("requested", capped.task.user_id),
        ("rejected", admin.id),
    ]


def test_an_unanswered_request_ends_the_task_even_when_switched_off(
    capped, monkeypatch
) -> None:
    # The Worker's sessions of this test are on its own connection.
    monkeypatch.setattr(outbox_tasks, "SessionLocal", analysis_tasks.SessionLocal)
    admin = capped.someone("admin")
    request_id = capped.ask()
    assert capped.sweep() == 0

    capped.expire()
    assert capped.as_user(admin, "GET").json() == []
    approve = f"/{request_id}/approve"
    assert capped.as_user(admin, "POST", approve).status_code == 409
    assert capped.task.status == "waiting_user"

    monkeypatch.setenv("TASK_BUDGET_APPROVAL_ENABLED", "false")
    get_settings.cache_clear()
    assert capped.sweep() == 1
    _ended_unfinished(capped, "budget_approval_expired")
    assert capped.sweep() == 0
    assert capped.audit()[-1][:2] == ("expired", None)


def test_the_asker_may_take_the_result_instead_and_withdraw(capped) -> None:
    admin = capped.someone("admin")
    request_id = capped.ask()
    assert capped.choose("decline") == 202
    assert capped.as_user(admin, "GET").json() == []
    approve = f"/{request_id}/approve"
    assert capped.as_user(admin, "POST", approve).status_code == 404
    assert capped.audit()[-1][:2] == ("withdrawn", capped.task.user_id)
    task = capped.work([])
    assert task.status == "completed" and task.answered_partially
