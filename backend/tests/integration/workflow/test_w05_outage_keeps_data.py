"""W0-5: when the model service fails on the document side of a mixed question,
the worker still publishes the data that was already there.  So it does (#250) when
a question about data alone stops in the review of its evidence.

Real worker, graph, DeepSeek gateway (with its own retry) and budget ledger; only
the provider client, the document search and the finished data node are faked.
"""

import json
from types import SimpleNamespace

import app.modules.knowledge.agent as knowledge_agent
import app.modules.workflow.tasks as analysis_tasks
import httpx
import pytest
from app.core.gateway import deepseek
from app.core.settings import get_settings
from app.modules.analysis.tool_protocol import ToolOutput, Toolset
from app.modules.conversations.service import _stopped_early
from app.modules.identity.models import User
from app.modules.organizations.models import Company
from app.modules.reporting import semantic_review_service
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.orchestration import nodes
from app.modules.workflow.tasks import process_analysis_task
from celery.exceptions import SoftTimeLimitExceeded
from openai import APIConnectionError, BadRequestError
from pydantic import SecretStr
from tests.integration.workflow.test_round2_race_repro import (  # noqa: F401
    _session,
    rows,
)
from tests.integration.workflow.test_w01_w06_worker_stops import task_row  # noqa: F401
from tests.unit.knowledge.test_tool_calling_knowledge_agent import _Rag

REQUEST = httpx.Request("POST", "http://model.test")
DOWN = APIConnectionError(request=REQUEST)
REFUSED = BadRequestError(
    "bad", response=httpx.Response(400, request=REQUEST), body=None
)
WRITTEN = json.dumps({"answer": "因为涨价。", "citations": [{"chunk_id": 7}]})
READY = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}
NO_RECORDS = {
    "status": "insufficient_evidence",
    "error_code": "no_matching_records",
    "evidence": [],
}
# #400: how the action loop hands over the same when documents came along.
LOOP_NO_RECORDS = {
    "status": "ready",
    "evidence": [
        {
            "purpose": "查询销售额",
            "sql": "SELECT total_amount FROM sales_orders WHERE false",
            "columns": ["total_amount"],
            "rows": [],
            "result_assessment": {"status": "no_matching_records", "reason": "无记录"},
        }
    ],
}
BUDGET = {
    "max_calls": 10,
    "max_calls_per_node": 4,
    "max_repairs": 2,
    "max_total_tokens": 20000,
    "max_cost": "1",
    "semantic_review_max_calls": 4,
}


def _evidence():
    return {"chunk_id": 7, "document_id": 1, "content": "因为涨价。", "score": 0.9}


@pytest.fixture
def outage(monkeypatch):
    """Start the task as if the data node had just finished; the provider then
    answers with the given script, its last entry repeated."""

    def start(*script, route="hybrid", data=READY, before=(), watermark=None):
        calls = []

        def create(**_kwargs):
            entry = script[min(len(calls), len(script) - 1)]
            calls.append(entry)
            if isinstance(entry, Exception):
                raise entry
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=entry, tool_calls=None),
                        finish_reason="stop",
                    )
                ],
                usage=None,
            )

        settings = get_settings().model_copy(
            update={"deepseek_api_key": SecretStr("test")}
        )
        monkeypatch.setattr(deepseek, "get_settings", lambda: settings)
        gateway = deepseek.DeepSeekGateway(sleeper=lambda _s: None)
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        monkeypatch.setattr(knowledge_agent, "get_model_gateway", lambda: gateway)
        after_data_node = "knowledge_node"
        if route == "data_only":
            after_data_node = "reviewer_node"
            monkeypatch.setattr(
                semantic_review_service, "get_model_gateway", lambda: gateway
            )
        rag = _Rag(
            ToolOutput(
                success=True,
                data={
                    "status": "ready",
                    "evidences": [_evidence()],
                    "system_prompt": "s",
                    "user_prompt": "u",
                    "allowed_chunk_ids": [7],
                },
            )
        )
        monkeypatch.setattr(
            nodes.knowledge, "build_toolset", lambda *_a: Toolset.of(rag)
        )
        real = analysis_tasks.run_analysis
        after_data = {
            "plan": {"action": "analyze", "route": route},
            "data_result": data,
            **({"data_watermark": watermark} if watermark else {}),
        }

        def run(*args, resume_next_node=None, resume_state=None, **kwargs):
            if resume_next_node is None:
                for state in before:
                    kwargs["checkpoint_callback"](
                        "reviewer_node", "smart_router_node", state
                    )
                kwargs["checkpoint_callback"]("data_node", after_data_node, after_data)
                resume_next_node, resume_state = after_data_node, after_data
            return real(
                *args,
                resume_next_node=resume_next_node,
                resume_state=resume_state,
                **kwargs,
            )

        monkeypatch.setattr(analysis_tasks, "run_analysis", run)
        return calls

    return start


def _budgeted(db, task_id, **changes):
    task = db.get(AnalysisTask, task_id)
    task.model_budget_snapshot = {**BUDGET, **changes}
    db.commit()


@pytest.fixture
def worker(task_row):  # noqa: F811
    db, task_id = task_row
    _budgeted(db, task_id)

    def run():
        process_analysis_task.run(task_id=task_id)
        return task()

    def task():
        db.expire_all()
        return db.get(AnalysisTask, task_id)

    return SimpleNamespace(
        run=run, task=task, budget=lambda **changes: _budgeted(db, task_id, **changes)
    )


def _retries_spent(monkeypatch):
    monkeypatch.setattr(
        analysis_tasks,
        "_retry_exhausted",
        lambda *_a, **_k: ("RetryableModelError", "不可用。", "retry_budget_exhausted"),
    )


def _assert_data_published(task, reason):
    assert task.status == "completed"
    assert task.answered_partially
    assert _stopped_early(task)  # the user may retry it
    assert task.result_data["publication"] == {
        "decision": "published_partial",
        "report_location": "report",
        "reason_code": reason,
    }
    assert task.result_data["report"]["confirmed_facts"]
    assert "100" in task.result_summary


def test_a_permanent_error_publishes_the_ready_data(outage, worker):
    calls = outage(REFUSED)
    _assert_data_published(worker.run(), "model_service_unavailable")
    assert len(calls) == 1


def test_an_outage_is_retried_first_then_publishes_the_ready_data(
    outage, worker, monkeypatch
):
    calls = outage(DOWN)
    with pytest.raises(analysis_tasks.RetryableAnalysisTaskError):
        worker.run()
    assert worker.task().status == "retrying"  # a full answer is still possible
    _retries_spent(monkeypatch)
    # The second attempt saved no state of its own: the data is what it resumed with.
    _assert_data_published(worker.run(), "model_service_unavailable")
    assert len(calls) == 4


def test_a_continued_task_says_that_its_data_changed_since(outage, worker, monkeypatch):
    """W3-8: the figures come from the first attempt; the second reads the watermark
    again, and what it finds must reach the published report."""
    then = {"sales_orders": {"latest": "2025-12-26", "rows": 10}}
    sold = {**READY["evidence"][0], "sql": "SELECT SUM(total_amount) FROM sales_orders"}
    outage(
        DOWN,
        data={**READY, "evidence": [sold]},
        watermark={"attempt_id": 0, "tables": then},  # no real attempt has id 0
    )
    monkeypatch.setattr(
        analysis_tasks,
        "measure",
        lambda _tools: {"sales_orders": {"latest": "2025-12-27", "rows": 11}},
    )
    with pytest.raises(analysis_tasks.RetryableAnalysisTaskError):
        worker.run()
    _retries_spent(monkeypatch)
    task = worker.run()
    _assert_data_published(task, "model_service_unavailable")
    notes = {
        item["code"]: item["message"]
        for item in task.result_data["report"]["limitations"]
    }
    assert "销售订单 2025-12-26" in notes["data_as_of"]
    assert "销售订单" in notes["data_changed"]


def test_an_outage_that_eats_the_budget_publishes_the_ready_data(outage, worker):
    calls = outage(DOWN)
    for _ in range(2):  # the gateway's own retry: two calls an attempt, four a node
        with pytest.raises(analysis_tasks.RetryableAnalysisTaskError):
            worker.run()
    _assert_data_published(worker.run(), "model_budget_exhausted")
    assert len(calls) == 4


def test_the_time_limit_publishes_the_ready_data(outage, worker):
    outage(SoftTimeLimitExceeded())
    _assert_data_published(worker.run(), "task_deadline_exceeded")


def _assert_not_semantically_reviewed(report):
    assert "semantic_review_not_run" in [item["code"] for item in report["limitations"]]


@pytest.mark.parametrize("review_calls", [0, 1])
def test_data_alone_is_published_when_its_review_spends_the_budget(
    outage, worker, review_calls
):
    """Before the first review call, or before the repair of its broken output."""
    calls = outage("not json", route="data_only")
    worker.budget(max_calls_per_node=review_calls)
    task = worker.run()
    _assert_data_published(task, "model_budget_exhausted")
    _assert_not_semantically_reviewed(task.result_data["report"])
    assert len(calls) == review_calls


def test_data_alone_is_published_when_its_review_runs_out_of_time(outage, worker):
    outage(SoftTimeLimitExceeded(), route="data_only")
    task = worker.run()
    _assert_data_published(task, "task_deadline_exceeded")
    _assert_not_semantically_reviewed(task.result_data["report"])


EMPTY_ROUND = {
    "plan": {"action": "analyze", "route": "hybrid"},
    "final_answer": "数据不足。",
    "review_result": {
        "review_status": "partial",
        "review_outcome": "partial",
        "report": {
            "executive_summary": "数据不足。",
            "limitations": [
                {"code": "data_empty", "message": "无数据。", "next_step": "重试。"}
            ],
        },
    },
}


def test_data_found_after_a_replan_wins_over_the_empty_first_round(outage, worker):
    outage(REFUSED, before=[EMPTY_ROUND])
    _assert_data_published(worker.run(), "model_service_unavailable")


@pytest.mark.parametrize("data", [None, READY])
def test_without_newer_data_the_empty_first_round_is_still_published(
    outage, worker, monkeypatch, data
):
    def broken(_state):
        raise ValueError("old checkpoint")

    # No newer data, or newer data whose report cannot be built.
    monkeypatch.setattr(analysis_tasks, "reviewer_node", broken)
    outage(REFUSED, before=[EMPTY_ROUND], data=data)
    task = worker.run()
    assert task.status == "incomplete"
    assert task.result_data["report"]["executive_summary"] == "数据不足。"


@pytest.mark.parametrize("data", [NO_RECORDS, LOOP_NO_RECORDS])
def test_confirmed_no_records_is_published(outage, worker, data):
    outage(REFUSED, data=data)
    task = worker.run()
    assert task.status == "completed"
    assert task.result_data["answer_result"]["kind"] == "confirmed_none"
    assert task.result_data["publication"]["decision"] == "published_partial"
    assert "没有找到匹配的记录" in task.result_summary
    report = task.result_data["report"]
    assert "没有找到匹配的记录" in report["executive_summary"]


def test_an_outage_in_the_support_check_keeps_the_answer(outage, worker):
    outage(WRITTEN, REFUSED)
    task = worker.run()
    assert task.status == "completed"
    assert task.answered_partially
    assert task.result_data["report"]["confirmed_facts"]
    knowledge = task.result_data["knowledge_result"]
    assert knowledge["error_code"] == "knowledge_support_unverified"
    assert [item["chunk_id"] for item in knowledge["evidences"]] == [7]


@pytest.mark.parametrize(
    "start",
    [
        {"route": "knowledge_only", "data": None},
        {"data": {"status": "failed", "error_code": "sql_failed", "evidence": []}},
    ],
)
def test_without_ready_data_the_task_still_fails(outage, worker, start):
    from app.core.exceptions import PermanentModelError

    outage(REFUSED, **start)
    with pytest.raises(PermanentModelError):
        worker.run()
    assert worker.task().status == "failed"


def test_a_report_that_cannot_be_built_leaves_the_stop_as_it_was(
    outage, worker, monkeypatch
):
    def broken(_state):
        raise ValueError("old checkpoint")

    outage(DOWN)
    _retries_spent(monkeypatch)
    monkeypatch.setattr(analysis_tasks, "reviewer_node", broken)
    task = worker.run()
    assert (task.status, task.error_type) == ("failed", "RetryableModelError")


@pytest.mark.parametrize(
    ("route", "stop"),
    [("hybrid", REFUSED), ("data_only", SoftTimeLimitExceeded())],
)
def test_a_strict_company_still_reviews_the_kept_report(
    outage,
    rows,  # noqa: F811
    route,
    stop,
):
    user_id, company_id, task_id = rows
    with _session(company_id) as db:
        db.get(Company, company_id).review_policy = "strict"
        db.get(User, user_id).default_output_mode = "report"
        _budgeted(db, task_id)
    outage(stop, route=route)
    process_analysis_task.run(task_id=task_id)
    with _session(company_id) as db:
        task = db.get(AnalysisTask, task_id)
        assert task.status == "awaiting_review"
        assert "report" not in task.result_data
        assert task.result_data["report_draft"]["confirmed_facts"]
        if route == "data_only":
            _assert_not_semantically_reviewed(task.result_data["report_draft"])
