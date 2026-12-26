"""#341: a task that spent its budget waits; its user adds more or ends it."""

from contextlib import nullcontext
from copy import deepcopy
from uuid import uuid4

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.settings import get_settings
from app.main import app
from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.repository import get_assistant_message_by_task_id
from app.modules.identity.authentication import get_current_user
from app.modules.identity.models import User
from app.modules.organizations.models import CompanyMember
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.tasks import process_analysis_task
from sqlalchemy.orm import Session
from tests.integration.conversations.test_conversation_state_snapshot import (
    _conversation,
    _send,
)
from tests.integration.workflow.test_w04_stop_keeps_result import KEPT

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")

PLANNED = {"plan": KEPT["plan"]}
FOUND = {**PLANNED, "data_result": {"status": "ready"}}
REVIEWED = {**FOUND, **KEPT}
TRIED = {"action": "replan", "failure_fingerprint": "tried"}
REFUSED = {
    **REVIEWED,
    "loop_history": [TRIED, {"action": "stop", "failure_fingerprint": "refused"}],
    "loop_stop_reason": "retry_budget_insufficient",
    "terminal_result": {"outcome": "completed", "reason": "retry_budget_insufficient"},
}
# How a run ends: the budget breaks off a node, or the router has no round left.
BROKEN_OFF = [
    ("data_node", "reviewer_node", FOUND),
    ("reviewer_node", "smart_router_node", REVIEWED),
]
ROUTER_STOP = [
    ("data_node", "reviewer_node", FOUND),
    ("reviewer_node", "smart_router_node", {**REVIEWED, "loop_history": [TRIED]}),
    ("smart_router_node", None, REFUSED),
]
DONE = [("smart_router_node", None, REVIEWED)]
# Documents only: no reviewed report and no data to publish.
DOCUMENTS = [
    (
        "knowledge_node",
        "reviewer_node",
        {**PLANNED, "knowledge_result": {"status": "ready"}},
    )
]


class Chat:
    """One conversation task, its page and its Worker, in the test's transaction."""

    def __init__(self, client, db: Session, conversation_id: int, monkeypatch) -> None:
        self.client, self.db, self.monkeypatch = client, db, monkeypatch
        self.conversation_id = conversation_id
        task, _ = _send(client, db, conversation_id, "销售额是多少？")
        self.task_id = task.id
        self.url = f"/conversations/{conversation_id}/tasks/{task.id}"
        self.resumed: list[tuple] = []
        connection = db.connection()
        monkeypatch.setattr(
            analysis_tasks,
            "SessionLocal",
            lambda: Session(
                bind=connection,
                autoflush=False,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            ),
        )
        # Its thread would use the same connection at the same time.
        monkeypatch.setattr(
            analysis_tasks, "_maintain_execution_lease", lambda _e: nullcontext()
        )

    def work(self, steps, *, layer: str = "task") -> AnalysisTask:
        """Run the Worker once; the graph saves ``steps`` and then ends as they do."""

        def run(*_a, checkpoint_callback, resume_next_node, resume_state, **_k):
            self.resumed.append((resume_next_node, resume_state))
            for step in steps:
                checkpoint_callback(*step)
            if steps[-1][1] is None:
                return deepcopy(steps[-1][2])  # the Worker writes in its report
            raise ModelBudgetExceeded("spent", layer=layer)

        self.monkeypatch.setattr(analysis_tasks, "run_analysis", run)
        self.db.commit()
        process_analysis_task.run(task_id=self.task_id)
        self.db.expire_all()
        return self.task

    @property
    def task(self) -> AnalysisTask:
        task = self.db.get(AnalysisTask, self.task_id)
        assert task is not None
        return task

    def message(self) -> ConversationMessage:
        message = get_assistant_message_by_task_id(self.db, task_id=self.task_id)
        assert message is not None
        return message

    def choose(self, action: str) -> int:
        status = self.client.post(f"{self.url}/{action}-budget").status_code
        self.db.expire_all()
        return status


@pytest.fixture
def switch(monkeypatch):
    def turn(on: bool) -> None:
        monkeypatch.setenv("TASK_BUDGET_EXTENSION_ENABLED", str(on).lower())
        get_settings.cache_clear()

    turn(True)
    yield turn
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.fixture
def chat(client, db_session, test_user, monkeypatch, switch):
    conversation_id = _conversation(client, db_session, test_user, monkeypatch).id
    return lambda: Chat(client, db_session, conversation_id, monkeypatch)


def test_switched_off_a_spent_budget_ends_the_task_as_before(chat, switch) -> None:
    switch(False)
    for steps in (BROKEN_OFF, ROUTER_STOP):
        ended = chat()
        task = ended.work(steps)
        assert task.status == "completed" and task.answered_partially
        assert task.budget_wait is None
        assert ended.choose("extend") == 409


def test_a_new_message_does_not_end_the_wait_for_budget(chat) -> None:
    """#262 completes a task whose question was answered; this one asked none."""
    asked = chat()
    asked.work(ROUTER_STOP)

    _send(asked.client, asked.db, asked.conversation_id, "回款是多少？")

    asked.db.expire_all()
    assert asked.task.status == "waiting_user"
    assert asked.choose("extend") == 202


def test_more_budget_goes_on_from_the_checkpoint_of_the_same_task(
    chat, monkeypatch
) -> None:
    # The first segment used the only attempt it had; the next has its own.
    monkeypatch.setenv("ANALYSIS_TASK_MAX_ATTEMPTS", "1")
    get_settings.cache_clear()
    asked = chat()
    task = asked.work(BROKEN_OFF[:1])

    assert (task.status, task.active_execution_id) == ("waiting_user", None)
    assert task.execution_attempts[0].finished_at is not None  # the Worker is free
    shown = asked.client.get(asked.url).json()
    assert shown["budget_wait"] == {
        "can_extend": True,
        "remaining": 2,
        "approval_expires_at": None,
    }
    assert (shown["report"], shown["can_retry"]) == (None, False)
    # The notice is no question back: the next question's history leaves it out.
    other, _ = _send(asked.client, asked.db, asked.conversation_id, "回款是多少？")
    contents = [m["content"] for m in other.context_snapshot["messages"]]
    assert asked.message().content not in contents

    spent = task.model_budget_snapshot["max_calls"]
    assert asked.choose("extend") == 202
    assert asked.choose("extend") == 409  # a second click adds nothing
    task = asked.task
    assert (task.id, task.status, task.completed_at) == (asked.task_id, "queued", None)
    assert task.model_budget_snapshot["max_calls"] == 2 * spent
    events = asked.db.query(AnalysisTaskOutboxEvent).filter_by(task_id=task.id)
    assert events.count() == 2  # its creation and this

    task = asked.work([("reviewer_node", "smart_router_node", REVIEWED), *DONE])
    node, state = asked.resumed[-1]
    assert (node, state["data_result"]) == ("reviewer_node", {"status": "ready"})
    assert task.status == "completed" and not task.answered_partially
    assert asked.client.get(asked.url).json()["budget_wait"] is None


def test_the_router_decides_again_with_the_history_that_really_ran(chat) -> None:
    asked = chat()
    assert asked.work(ROUTER_STOP).status == "waiting_user"
    assert asked.choose("extend") == 202

    asked.work(DONE)
    node, state = asked.resumed[-1]
    assert node == "smart_router_node"
    assert state["loop_history"] == [TRIED]
    assert "loop_stop_reason" not in state
    assert state["data_result"] == {"status": "ready"}


@pytest.mark.parametrize("steps", [BROKEN_OFF, ROUTER_STOP, DOCUMENTS])
@pytest.mark.parametrize("later_off", [False, True])
def test_ending_the_wait_gives_what_the_task_gave_without_it(
    chat, switch, monkeypatch, steps, later_off
) -> None:
    # Also when the execution that stopped was the last one the task had.
    monkeypatch.setenv("ANALYSIS_TASK_MAX_ATTEMPTS", "1")
    switch(False)
    before = chat()
    expected = before.work(steps)

    switch(True)
    asked = chat()
    assert asked.work(steps).status == "waiting_user"
    switch(not later_off)
    assert asked.task.budget_wait["can_extend"] is not later_off
    assert asked.choose("decline") == 202
    task = asked.work([])

    assert len(asked.resumed) == 1  # the graph did not run again
    assert (task.status, task.result_summary) == (
        expected.status,
        expected.result_summary,
    )
    for key in ("report", "publication", "answer_result"):
        assert task.result_data.get(key) == expected.result_data.get(key), key
    assert asked.message().content == before.message().content
    assert task.model_budget_snapshot == expected.model_budget_snapshot


def test_a_crash_while_ending_the_wait_ends_it_again(chat, monkeypatch) -> None:
    asked = chat()
    asked.work(ROUTER_STOP)
    asked.choose("decline")
    save = analysis_tasks._save_workflow_result
    failures = [analysis_tasks.RetryableAnalysisTaskError("try again")]

    def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return save(*args, **kwargs)

    monkeypatch.setattr(analysis_tasks, "_save_workflow_result", flaky)
    with pytest.raises(analysis_tasks.RetryableAnalysisTaskError):
        asked.work([])
    asked.db.expire_all()
    assert asked.task.status == "retrying"
    task = asked.work([])
    assert task.status == "completed" and task.answered_partially
    assert len(asked.resumed) == 1


def test_only_progress_in_the_last_segment_offers_another_and_never_a_third(
    chat,
) -> None:
    nothing = chat()
    planned = [("planner_node", "data_node", PLANNED)]
    assert nothing.work(planned).status == "incomplete"

    # The router saves the first segment's evidence again; that is no progress.
    stuck = chat()
    stuck.work(BROKEN_OFF)
    stuck.choose("extend")
    repeated = [("smart_router_node", "reviewer_node", REVIEWED)]
    assert stuck.work(repeated).status == "completed"

    asked = chat()
    for remaining in (2, 1):
        assert asked.work(BROKEN_OFF).budget_wait["remaining"] == remaining
        assert asked.choose("extend") == 202
    assert asked.work(BROKEN_OFF).status == "completed"


def test_a_monthly_cap_offers_and_adds_nothing(chat, monkeypatch) -> None:
    capped = chat()
    assert capped.work(BROKEN_OFF, layer="company").status == "completed"

    asked = chat()
    budget = asked.work(BROKEN_OFF).model_budget_snapshot
    monkeypatch.setenv("COMPANY_MONTHLY_MODEL_MAX_COST", "0.01")
    get_settings.cache_clear()
    refused = asked.client.post(f"{asked.url}/extend-budget")
    assert refused.status_code == 409
    assert "公司本月的模型额度" in refused.json()["message"]
    asked.db.expire_all()
    assert asked.task.status == "waiting_user"
    assert asked.task.model_budget_snapshot == budget


def test_only_the_member_who_asked_may_choose_and_only_with_analysis_rights(
    chat,
) -> None:
    asked = chat()
    budget = asked.work(BROKEN_OFF).model_budget_snapshot
    own = asked.db.query(CompanyMember).filter_by(user_id=asked.task.user_id).one()
    # So an added segment is always paid by the member the task belongs to.
    colleague = User(name="colleague", api_key=f"colleague-{uuid4().hex}")
    asked.db.add(colleague)
    asked.db.flush()
    asked.db.add(
        CompanyMember(
            company_id=own.company_id,
            user_id=colleague.id,
            role="owner",
            status="approved",
        )
    )
    asked.db.commit()
    as_owner = app.dependency_overrides[get_current_user]
    app.dependency_overrides[get_current_user] = lambda: colleague
    assert [asked.choose(a) for a in ("extend", "decline")] == [404, 404]

    app.dependency_overrides[get_current_user] = as_owner
    own.role = "viewer"
    asked.db.commit()
    assert [asked.choose(a) for a in ("extend", "decline")] == [403, 403]
    assert asked.task.status == "waiting_user"
    assert asked.task.model_budget_snapshot == budget
