"""W4-1: the rerun of a crashed step reuses the answers its first run paid for.

Real worker, DeepSeek gateway and budget ledger; the provider client is faked.
"""

import json
from types import SimpleNamespace

import pytest
from app.core.gateway import deepseek
from app.core.gateway.base import ToolChatResponse
from app.core.settings import get_settings
from app.modules.runtime import model_tiers
from app.modules.runtime.model_governance import model_node_scope
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution import recover_expired_executions
from app.modules.workflow.tasks import process_analysis_task
from httpx import Request
from openai import APITimeoutError
from pydantic import SecretStr
from tests.integration.workflow.test_w01_w06_worker_stops import task_row  # noqa: F401
from tests.integration.workflow.test_w04_timeout_recover import (
    Killed,
    _expire_lease,
    _graph,
    _task,
    company_task,  # noqa: F401
)
from tests.integration.workflow.test_w05_outage_keeps_data import (
    WRITTEN,
    outage,  # noqa: F401
    worker,  # noqa: F401
)

SUPPORTED = json.dumps(
    {"verdicts": [{"index": 0, "verdict": "supported", "chunk_ids": [7]}]}
)
TOOLS = [{"type": "function", "function": {"name": "sql_query", "parameters": {}}}]


@pytest.fixture
def provider(monkeypatch):
    """A gateway whose provider answers "答1", "答2", ... and counts its calls."""
    asked = []

    def create(**request):
        asked.append(request)
        message = SimpleNamespace(content=f"答{len(asked)}", tool_calls=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    settings = get_settings().model_copy(update={"deepseek_api_key": SecretStr("t")})
    monkeypatch.setattr(deepseek, "get_settings", lambda: settings)
    gateway = deepseek.DeepSeekGateway(sleeper=lambda _s: None)
    gateway.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    return SimpleNamespace(gateway=gateway, asked=asked)


def _asks(gateway, answers, *questions, then):
    """In data_node: ask each question, a list of messages with tools; then stop."""

    def attempt(*, stage_callback, **_kwargs):
        stage_callback("querying_data", "data_node")
        for question in questions:
            answers.append(
                gateway.chat(question)
                if isinstance(question, str)
                else gateway.chat_with_tools(question, TOOLS)
            )
        raise then

    return attempt


def _crash(ct) -> None:
    with pytest.raises(Killed):
        process_analysis_task.run(task_id=ct.id)
    _expire_lease(ct, ran_seconds=10)
    assert recover_expired_executions(ct.db) == [ct.id]


def _run_to_the_end(ct) -> None:
    with pytest.raises(ValueError, match="stop"):
        process_analysis_task.run(task_id=ct.id)


def test_a_crashed_step_reuses_its_answers_and_pays_once(
    monkeypatch,
    company_task,  # noqa: F811
    provider,
):
    first, second = [], []
    chat = [{"role": "user", "content": "查销售额"}]
    # The same question twice in one step: its answers come back in order.
    _graph(
        monkeypatch,
        _asks(provider.gateway, first, "问", "问", chat, then=Killed()),
        _asks(
            provider.gateway, second, "问", "问", chat, "新", then=ValueError("stop")
        ),
    )
    _crash(company_task)
    spent = _task(company_task).model_budget_usage
    _run_to_the_end(company_task)

    assert first == ["答1", "答2", ToolChatResponse(text="答3")]
    assert second == [*first, "答4"]
    assert len(provider.asked) == 4
    usage = _task(company_task).model_budget_usage
    assert usage["calls"] == spent["calls"] + 1  # only the new question
    reused = (
        company_task.db.query(WorkflowEvent.details)
        .filter(
            WorkflowEvent.task_id == company_task.id,
            WorkflowEvent.event_type == "model_output_reused",
        )
        .order_by(WorkflowEvent.id)
        .all()
    )
    paid = (
        company_task.db.query(ModelCallRecord.model_call_id)
        .filter(ModelCallRecord.task_id == company_task.id)
        .order_by(ModelCallRecord.id)
        .limit(3)
    )
    assert [d["model_call_id"] for (d,) in reused] == [row[0] for row in paid]
    # The log refers to the answer; it never holds it.
    assert "答" not in json.dumps([d for (d,) in reused], ensure_ascii=False)


def test_a_step_that_failed_asks_again(
    monkeypatch,
    company_task,  # noqa: F811
    provider,
):
    answers = []
    _graph(
        monkeypatch,
        _asks(provider.gateway, answers, "问", then=ConnectionError("down")),
        _asks(provider.gateway, answers, "问", then=Killed()),
        _asks(provider.gateway, answers, "问", then=ValueError("stop")),
    )
    with pytest.raises(Exception):  # noqa: B017 - Celery's retry, or the error itself
        process_analysis_task.run(task_id=company_task.id)
    assert _task(company_task).status == "retrying"
    _crash(company_task)
    _run_to_the_end(company_task)
    # Never the first attempt's answer: the failure may have come from it.
    assert answers == ["答1", "答2", "答2"]


def test_a_node_with_its_own_allowance_reuses_its_answer(
    monkeypatch,
    company_task,  # noqa: F811
    provider,
):
    """Issue #324: with its one call spent, the rerun got no answer at all."""
    task = _task(company_task)
    task.model_budget_snapshot = {
        **task.model_budget_snapshot,
        "state_extract_max_calls": 1,
    }
    company_task.db.commit()
    answers = []

    def attempt(then):
        def run(*, stage_callback, **_kwargs):
            stage_callback("planning", "planner_node")
            with model_node_scope("state_extract"):
                answers.append(provider.gateway.chat("问"))
            raise then

        return run

    _graph(monkeypatch, attempt(Killed()), attempt(ValueError("stop")))
    _crash(company_task)
    _run_to_the_end(company_task)
    assert answers == ["答1", "答1"]
    assert len(provider.asked) == 1


def test_a_rerun_finds_the_answer_the_main_model_gave_for_a_failed_tier(
    monkeypatch,
    company_task,  # noqa: F811
    provider,
):
    """Issue #331: the rerun asked the small model again, was refused and gave up."""
    task = _task(company_task)
    task.model_budget_snapshot = {
        **task.model_budget_snapshot,
        "state_extract_max_calls": 1,
    }
    company_task.db.commit()
    small_asked, answers = [], []

    def time_out(**request):
        small_asked.append(request)
        raise APITimeoutError(request=Request("POST", "https://example.invalid"))

    small = deepseek.DeepSeekGateway("small-model", transient_max_retries=0)
    small.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=time_out))
    )

    def attempt(then):
        def run(*, stage_callback, **_kwargs):
            # A new process knows of no pause.
            monkeypatch.setattr(model_tiers, "_paused_until", {})
            tiered = model_tiers.TieredGateway("small", small, provider.gateway)
            stage_callback("planning", "state_extract_node")
            with model_node_scope("state_extract"):
                answers.append(tiered.chat("问"))
            raise then

        return run

    _graph(monkeypatch, attempt(Killed()), attempt(ValueError("stop")))
    _crash(company_task)
    spent = _task(company_task).model_budget_usage
    _run_to_the_end(company_task)
    assert answers == ["答1", "答1"]
    assert len(small_asked) == len(provider.asked) == 1
    usage = _task(company_task).model_budget_usage
    assert usage["calls"] == spent["calls"] == 2


def test_a_call_outside_a_step_keeps_no_output(
    monkeypatch,
    company_task,  # noqa: F811
    provider,
):
    def attempt(**_kwargs):
        provider.gateway.chat("问")
        raise ValueError("stop")

    _graph(monkeypatch, attempt)
    _run_to_the_end(company_task)
    _task(company_task)
    call = company_task.db.query(ModelCallRecord).filter_by(task_id=company_task.id)
    assert (call.one().idempotency_key, call.one().recorded_output) == (None, None)


def test_the_real_knowledge_node_asks_the_same_question_again(
    outage,  # noqa: F811
    worker,  # noqa: F811
    task_row,  # noqa: F811
    monkeypatch,
):
    """Whether a rerun builds the very same prompt decides whether any of this helps."""
    from app.modules.workflow.orchestration import node_runner

    calls = outage(WRITTEN, SUPPORTED)  # the answer, then its support check
    # The node is done but its result is not saved; the second time, just stop there.
    stops = iter([Killed(), ValueError("stop")])

    def stop(*_args, **_kwargs):
        raise next(stops)

    monkeypatch.setattr(node_runner, "_checkpoint", stop)
    db, task_id = task_row
    ct = SimpleNamespace(db=db, id=task_id)
    _crash(ct)
    asked = len(calls)
    _run_to_the_end(ct)
    _task(ct)
    reused = (
        db.query(WorkflowEvent)
        .filter_by(task_id=task_id, event_type="model_output_reused")
        .all()
    )
    assert asked == len(calls) == len(reused) == 2
