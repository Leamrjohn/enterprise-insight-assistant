"""#251: when a later lookup is down, the documents already found still answer; an
outage without a cited answer stays an outage, and a denial never answers."""

import json

import pytest
from app.modules.analysis.tool_protocol import ToolOutput
from app.modules.reporting.composer import compose_report
from app.modules.reporting.schemas import has_gaps
from tests.unit.knowledge.test_support_check import _verdicts
from tests.unit.knowledge.test_tool_calling_knowledge_agent import (
    NOTHING,
    _agent,
    _call,
    _evidence,
    _input,
    _Rag,
    _ready,
    _Scripted,
)

ANSWER = "退货需要主管审批。"
DOWN = ToolOutput(
    success=False, error="文档检索暂时不可用", error_code="rag_search_unavailable"
)
DENIED = ToolOutput(
    success=False, error="无权", error_code="tool_document_scope_denied"
)
SPENT = ToolOutput(success=False, error="次数用完", error_code="tool_budget_exhausted")


class _Recording(_Scripted):
    """Keeps the prompts of plain calls: the fixed route's answer."""

    def __init__(self, searches, written):
        super().__init__(
            [_call("search_documents", {"query": f"词{n}"}) for n in range(searches)]
        )
        self.written = written
        self.prompts = []

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        self.prompts.append(prompt)
        return self.written


def _written(*chunk_ids):
    return json.dumps(
        {"answer": ANSWER, "citations": [{"chunk_id": c} for c in chunk_ids]},
        ensure_ascii=False,
    )


def _run(*found, written=None):
    rag = _Rag(*found)
    gateway = _Recording(len(found) - 1, written or _written(7))
    return _agent(rag, gateway).run(_input()), rag, gateway


def test_the_first_search_answers_when_the_second_is_down():
    first = _ready(_evidence())
    first.data["degraded"] = True
    output, rag, gateway = _run(first, DOWN)
    assert output.success and output.answer == ANSWER
    assert [item["chunk_id"] for item in output.evidence] == [7]
    assert output.attempts["search_interrupted"] is True
    assert output.attempts["degraded"] == ["rerank"]
    assert output.attempts["tool_loop"]["stop_reason"] == "unavailable"
    assert len(rag.seen) == 2  # not searched again while the service is down
    assert len(gateway.prompts) == 1


def test_every_search_before_the_outage_counts():
    output, _, gateway = _run(
        _ready(_evidence()),
        _ready(_evidence(8, "退货须在七天内提出。")),
        DOWN,
        written=_written(7, 8),
    )
    assert [item["chunk_id"] for item in output.evidence] == [7, 8]
    assert "退货须在七天内提出。" in gateway.prompts[0]


@pytest.mark.parametrize(
    ("first", "written"),
    [
        (NOTHING, None),  # nothing to answer from
        (_ready(_evidence()), "不是 JSON"),
        (_ready(_evidence()), _written(999)),  # cites what was never found
    ],
)
def test_without_a_cited_answer_the_outage_is_reported(first, written):
    output, _, _ = _run(first, DOWN, written=written)
    assert not output.success
    assert output.error_code == "rag_search_unavailable"


@pytest.mark.parametrize("kept", [True, False])
def test_the_sentences_the_check_keeps_decide_which_it_is(kept):
    """One supported sentence is a partial answer; none at all is the outage."""
    gateway = _Recording(1, None)
    both = {"answer": ANSWER + "运费由公司承担。", "citations": [{"chunk_id": 7}]}
    replies = [
        json.dumps(both, ensure_ascii=False),
        _verdicts(("supported" if kept else "unsupported", [7]), ("unsupported", [])),
    ]
    gateway.chat = lambda *args, **kwargs: replies.pop(0)
    agent = _agent(_Rag(_ready(_evidence()), DOWN), gateway)
    agent._support_check = True
    output = agent.run(_input())
    assert replies == []
    if kept:
        assert output.answer == ANSWER
        assert output.attempts["search_interrupted"] is True
    else:
        assert output.error_code == "rag_search_unavailable"


@pytest.mark.parametrize("stopped", [DENIED, SPENT])
def test_a_denial_or_a_spent_budget_still_ends_the_search(stopped):
    output, _, gateway = _run(_ready(_evidence()), stopped)
    assert not output.success
    assert output.error_code == stopped.error_code
    assert gateway.prompts == []


@pytest.mark.parametrize("interrupted", [True, False])
def test_the_report_says_the_search_was_cut_short(interrupted):
    report = compose_report(
        data_result={"status": "not_run"},
        knowledge_result={
            "status": "ready",
            "answer": ANSWER,
            "evidences": [_evidence()],
            "attempts": {"search_interrupted": True} if interrupted else {},
        },
        route="knowledge_only",
    )
    assert report.document_findings
    codes = [item.code for item in report.limitations]
    assert ("document_search_interrupted" in codes) is interrupted
    assert has_gaps([item.model_dump() for item in report.limitations]) is interrupted
