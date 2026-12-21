"""antigravity #2002 must-fix 3: four broad fallbacks no longer swallow the
task's soft time limit."""

from types import SimpleNamespace

import pytest
from app.modules.analysis.data import template_query
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.knowledge import tool as tool_module
from app.modules.knowledge.tool import RAGTool
from app.modules.memory.service import _embed_query_safely
from app.modules.runtime.tools import mcp_client
from celery.exceptions import SoftTimeLimitExceeded
from tests.unit.knowledge.test_rerank_degrade import _Broken, _run, rag  # noqa: F401


def _timeout(*_a, **_k):
    raise SoftTimeLimitExceeded()


def test_a_degrading_rerank_does_not_swallow_it(rag, monkeypatch):  # noqa: F811
    monkeypatch.setattr(tool_module, "rerank_evidences", _timeout)
    with pytest.raises(SoftTimeLimitExceeded):
        _run(RAGTool(reranker=_Broken(), degrade_on_rerank_failure=True))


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
