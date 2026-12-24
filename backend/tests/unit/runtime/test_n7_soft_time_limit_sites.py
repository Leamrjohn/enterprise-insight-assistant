"""antigravity #2002 must-fix 3, W0-4: broad fallbacks and third-party clients
do not swallow the task's soft time limit."""

from contextlib import nullcontext
from types import SimpleNamespace

import anyio
import httpx
import pytest
from app.core.gateway import deepseek
from app.core.gateway import openai as openai_gateway
from app.core.gateway.base import create_completion
from app.core.settings import get_settings
from app.modules.analysis.data import template_query
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.knowledge import tool as tool_module
from app.modules.knowledge.tool import RAGTool
from app.modules.memory.service import _embed_query_safely
from app.modules.runtime.tools import mcp_client
from app.modules.workflow import tasks
from celery.exceptions import SoftTimeLimitExceeded
from openai import APIConnectionError, OpenAI
from pydantic import SecretStr
from tests.unit.knowledge.test_rerank_degrade import _Broken, _run, rag  # noqa: F401


def _timeout(*_a, **_k):
    raise SoftTimeLimitExceeded()


def test_a_degrading_rerank_does_not_swallow_it(rag, monkeypatch):  # noqa: F811
    settled = []
    monkeypatch.setattr(
        tool_module, "record_interrupted_call", lambda _s, **call: settled.append(call)
    )
    monkeypatch.setattr(tool_module, "rerank_evidences", _timeout)
    with pytest.raises(SoftTimeLimitExceeded):
        _run(RAGTool(reranker=_Broken(), degrade_on_rerank_failure=True))
    assert len(settled) == 1  # not left reserved in the ledger


def test_the_search_fallback_does_not_swallow_it(rag, monkeypatch):  # noqa: F811
    monkeypatch.setattr(tool_module, "retrieve_evidence", _timeout)
    with pytest.raises(SoftTimeLimitExceeded):
        _run(RAGTool(reranker=_Broken()))


def test_the_tool_service_client_does_not_swallow_it(monkeypatch):
    async def call(*_a, **_k):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(mcp_client, "_call", call)
    with pytest.raises(SoftTimeLimitExceeded):
        mcp_client.call_tool("s", "t", {}, None, key=b"k", timeout_seconds=1)


def test_the_template_query_does_not_swallow_it(monkeypatch):
    monkeypatch.setattr(
        template_query,
        "DataRequest",
        SimpleNamespace(model_validate=lambda _p: object()),
    )
    monkeypatch.setattr(
        template_query,
        "compile_business_query",
        lambda _r: SimpleNamespace(sql="select 1", parameters={}),
    )
    monkeypatch.setattr(template_query, "execute_registered_readonly_query", _timeout)
    with pytest.raises(SoftTimeLimitExceeded):
        template_query.TemplateQueryTool().execute(ToolInput(parameters={}))


def test_the_memory_query_embedding_does_not_swallow_it():
    with pytest.raises(SoftTimeLimitExceeded):
        _embed_query_safely("q", embedder=SimpleNamespace(embed=_timeout))


def test_the_reranker_does_not_wrap_it(monkeypatch):
    import sys

    from app.modules.knowledge.rag import reranker as reranker_module

    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "torch.nn", SimpleNamespace(Sigmoid=lambda: None))
    monkeypatch.setattr(
        reranker_module, "_get_model", lambda _n: SimpleNamespace(predict=_timeout)
    )
    with pytest.raises(SoftTimeLimitExceeded):
        reranker_module.LocalCrossEncoderReranker("m").score("q", ["a"])


def test_the_retrieval_embedding_does_not_wrap_it():
    from app.modules.knowledge.rag.retrieval import retrieve_evidence

    with pytest.raises(SoftTimeLimitExceeded):
        retrieve_evidence(
            db=None,
            question="q",
            embedder=SimpleNamespace(embed=_timeout),
            company_id=1,
            top_k=3,
        )


def test_the_circuit_breaker_store_does_not_swallow_it():
    from app.modules.runtime.tool_guard import CircuitBreaker

    breaker = CircuitBreaker.__new__(CircuitBreaker)
    with pytest.raises(SoftTimeLimitExceeded):
        breaker._safely(_timeout, None)


def _client(transport):
    return OpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(transport)),
    )


@pytest.mark.parametrize(
    ("module", "gateway", "key"),
    [
        (deepseek, deepseek.DeepSeekGateway, "deepseek_api_key"),
        (openai_gateway, openai_gateway.OpenAIGateway, "openai_api_key"),
    ],
)
def test_the_model_sdk_does_not_turn_it_into_a_connection_error(
    monkeypatch, module, gateway, key
):
    settings = get_settings().model_copy(update={key: SecretStr("test")})
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    model = gateway(model_name="gpt-4o-mini", sleeper=lambda _s: None)
    model.client = _client(_timeout)
    with pytest.raises(SoftTimeLimitExceeded):
        model.chat("q")


def test_a_real_connection_error_stays_one():
    def refused(_request):
        raise httpx.ConnectError("refused")

    with pytest.raises(APIConnectionError):
        create_completion(_client(refused), model="m", messages=[])


def test_the_tool_service_client_finds_it_inside_a_task_group(monkeypatch):
    async def call(*_a, **_k):
        async with anyio.create_task_group():
            raise SoftTimeLimitExceeded()

    monkeypatch.setattr(mcp_client, "_call", call)
    with pytest.raises(SoftTimeLimitExceeded):
        mcp_client.call_tool("s", "t", {}, None, key=b"k", timeout_seconds=1)


def test_the_memory_rerank_does_not_swallow_it():
    from app.modules.memory.service import _rerank_vector_route

    with pytest.raises(SoftTimeLimitExceeded):
        _rerank_vector_route(SimpleNamespace(score=_timeout), "q", [])


@pytest.mark.parametrize(
    ("dependency", "step"),
    [
        (
            "extract_question_facts",
            lambda db, record: tasks._record_question_facts(db, record, None),
        ),
        (
            "rule_question",
            lambda db, record: tasks._record_plan_rules(db, record, None, {}),
        ),
        (
            "save_state",
            lambda db, record: tasks._save_conversation_state(db, record, {}),
        ),
        (
            "persist_report_memory",
            lambda db, record: tasks._remember_report(db, record, None),
        ),
        (
            "create_conversation_summary_event",
            lambda db, record: tasks._queue_summary(db, record),
        ),
        (
            "coverage_by_point",
            lambda db, record: tasks._save_coverage(db, record, {}, None),
        ),
    ],
)
def test_an_optional_step_of_the_task_does_not_swallow_it(
    monkeypatch, dependency, step
):
    monkeypatch.setattr(tasks, dependency, _timeout)
    monkeypatch.setattr(
        tasks, "get_settings", lambda: SimpleNamespace(conversation_summary_mode="on")
    )
    record = SimpleNamespace(
        id=1,
        company_id=1,
        conversation_id=1,
        question="q",
        context_snapshot={tasks.STATE_SNAPSHOT_KEY: {"version": 1}},
        model_budget_snapshot={"summary_max_calls": 1},
    )
    db = SimpleNamespace(begin_nested=nullcontext, flush=lambda: None, add_all=list)
    with pytest.raises(SoftTimeLimitExceeded):
        step(db, record)


def test_a_swallowed_limit_stops_the_task_at_the_next_node():
    with pytest.raises(SoftTimeLimitExceeded):
        tasks._is_cancelled(None, None, stop_at=0)


def test_the_hard_limit_leaves_time_to_publish_and_ends_within_the_lease():
    from app.core.config.model import MAX_LLM_TIMEOUT_SECONDS
    from app.core.settings import EXECUTION_LEASE_SECONDS

    task = tasks.process_analysis_task
    grace = task.time_limit - task.soft_time_limit
    assert MAX_LLM_TIMEOUT_SECONDS < grace < EXECUTION_LEASE_SECONDS
