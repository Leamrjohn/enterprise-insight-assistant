"""Issue #276: documents count as silent only when a finished check left nothing but
sentences saying so.  The sentence naming them is written by code."""

import hashlib
import json

import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.knowledge.rag.support import _silent
from app.modules.reporting.citation_patterns import document_title
from app.modules.reporting.composer import compose_report
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.workflow.lifecycle.publication import answer_result, decide_completion
from tests.unit.knowledge.test_support_check import _Gateway, _verdicts
from tests.unit.knowledge.test_tool_calling_knowledge_agent import (
    _agent,
    _call,
    _Rag,
    _ready,
    _Scripted,
    _submit,
)

SILENT = "资料未说明调薪幅度。"
NONE = "knowledge_confirmed_none"
UNSURE = "knowledge_no_supported_claim"


def _passage(chunk_id=7, name="2025年返利政策.md", content="返利按季度结算。", **over):
    source = {
        "document_name": name,
        "version_number": 2,
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
    }
    return {
        "chunk_id": chunk_id,
        "document_id": chunk_id,
        "content": content,
        "score": 0.9,
        "source": source,
        **over,
    }


def _ask(answer, *verdicts, passages=None, raw=None, **data):
    passages = passages or [_passage()]
    found = _ready(*passages)
    found.data.update(data)
    first = json.dumps(
        {"answer": answer, "citations": [{"chunk_id": passages[0]["chunk_id"]}]},
        ensure_ascii=False,
    )
    return KnowledgeAgent(
        rag_tool=_Rag(found),
        gateway=_Gateway(first, raw or _verdicts(*verdicts)),
        support_check=True,
    ).run(AgentInput(question="调薪幅度是多少？", user_id=1, context={}))


BOUNDARY = ("boundary", [])


def test_silent_documents_are_named_by_code():
    output = _ask(
        SILENT, BOUNDARY, passages=[_passage(), _passage(8), _passage(9, "制度.pdf")]
    )
    assert (output.error_code, output.evidence) == (NONE, [])
    assert output.answer == SILENT  # the semantic review reads what it read before
    searched = output.attempts["searched"]
    assert searched["statement"] == (
        "在已检索的《2025年返利政策.md》《制度.pdf》中未找到能回答该问题的内容。"
    )
    assert [p["chunk_id"] for p in searched["passages"]] == [7, 8, 9]
    assert searched["passages"][0]["source"]["version_number"] == 2
    assert "content" not in searched["passages"][0]


@pytest.mark.parametrize(
    ("answer", "verdicts", "changed"),
    [
        # One sentence was removed: something was said that nothing supports.
        (SILENT + "预计为5%。", (BOUNDARY, ("unsupported", [])), {}),
        (SILENT + "适用于2020年。", (BOUNDARY, ("not_applicable", [])), {}),
        (SILENT + "另见附件。", (BOUNDARY,), {}),  # no verdict for the second
        # A denied fact the check mistook for a limit.
        ("公司没有调薪。", (BOUNDARY,), {}),
        (SILENT + "公司没有调薪。", (BOUNDARY, BOUNDARY), {}),
        ("无法回答该问题。", (BOUNDARY,), {}),
        # The search was not complete.
        (SILENT, (BOUNDARY,), {"degraded": True}),
        (SILENT, (BOUNDARY,), {"unindexed_document_ids": [3]}),
        (SILENT, (BOUNDARY,), {"passages": [_passage(), _passage(8)], "allowed": [7]}),
        # An excerpt, and a passage whose hash was never taken.
        (SILENT, (BOUNDARY,), {"passages": [_passage() | {"content": "返利。"}]}),
        (SILENT, (BOUNDARY,), {"passages": [_passage(source=None)]}),
    ],
)
def test_anything_less_stays_insufficient(answer, verdicts, changed):
    changed = dict(changed)
    if "allowed" in changed:
        changed["allowed_chunk_ids"] = changed.pop("allowed")
    output = _ask(answer, *verdicts, **changed)
    assert output.error_code == UNSURE
    assert "searched" not in (output.attempts or {})


def test_an_unfinished_check_confirms_nothing():
    assert _ask(SILENT, raw="not json").error_code == "knowledge_support_unverified"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1. 资料中没有明确说明调薪幅度。", True),
        ("在所提供的资料中，未找到关于收购的内容。", True),
        ("《返利政策》未提及比例，因此无法回答该问题。", True),
        ("因此无法判断具体原因。", False),
        ("供应商的检测文件未提供。", None),
        ("公司没有裁员，资料未说明原因。", None),
        ("资料未说明原因，但上限为520元。", None),
        ("本办法不适用于华南区。", None),
        ("资料显示没有发现违规。", None),
        ("没有提供折扣。", None),
        ("根据公司资料，没有找到相关说明。", True),
        ("资料未提供供应商的应收账款数据。", True),
        ("根据公司资料，没有提供折扣。", None),
        ("根据现有资料，没有涉及诉讼。", None),
        ("文件未列出的费用不予报销。", None),
        ("资料未说明原因但上限为520元。", None),
        ("相关材料未提供。", None),
        ("公司材料未提供给税务局。", None),
    ],
)
def test_only_the_material_can_be_silent(text, expected):
    assert _silent(text) is expected


@pytest.mark.parametrize(
    "name",
    [None, "", "长" * 61, "a》b", "x\n[引用:3]", "来源：12", "a\u202eb", "chunk_id=8"],
)
def test_an_unsafe_file_name_is_counted_not_printed(name):
    assert document_title(name) is None
    output = _ask(SILENT, BOUNDARY, passages=[_passage(), _passage(8, name)])
    assert output.attempts["searched"]["statement"] == (
        "在已检索的《2025年返利政策.md》及另外 1 份资料中未找到能回答该问题的内容。"
    )
    alone = _ask(SILENT, BOUNDARY, passages=[_passage(8, name)])
    assert alone.attempts["searched"]["statement"].startswith("在已检索的 1 份资料中")


def test_the_tool_loop_follows_the_same_rule():
    def run(*found):
        gateway = _Scripted(
            [
                _call("search_documents", {"query": "调薪"}),
                _submit(answer=SILENT),
            ],
            chat_output=_verdicts(BOUNDARY),
        )
        agent = _agent(_Rag(*found), gateway)
        agent._support_check = True
        return agent.run(AgentInput(question="调薪幅度？", user_id=1, context={}))

    whole = _ready(_passage())
    output = run(whole, _ready(_passage(8, "制度.md")))
    assert output.error_code == NONE
    assert (
        "《2025年返利政策.md》《制度.md》" in output.attempts["searched"]["statement"]
    )
    assert output.attempts["tool_loop"]["searches"] == 2
    degraded = _ready(_passage(8))
    degraded.data["degraded"] = True
    assert run(whole, degraded).error_code == UNSURE


def test_a_stopped_task_keeps_the_confirmed_none():
    knowledge = {"status": "insufficient_evidence", "error_code": NONE}
    report = compose_report(
        data_result={}, knowledge_result=knowledge, route="knowledge_only"
    )
    decision = decide_completion(
        final_answer="在已检索的资料中未找到。",
        terminal_outcome="insufficient_evidence",
        terminal_reason="task_deadline_exceeded",
        review_status="partial",
        report=report,
        company_id=1,
        knowledge_result=knowledge,
    )
    # The retry button reads the stop reason.
    assert (decision.task_status, decision.reason_code) == (
        "completed",
        "task_deadline_exceeded",
    )
    answer = answer_result(
        decision=decision,
        outcome="insufficient_evidence",
        report=report,
        data_result=None,
        knowledge_result=knowledge,
    )
    assert answer == {"kind": "confirmed_none", "reason_code": NONE}


DATA = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}


def _review(route, data=None):
    output = _ask(SILENT, BOUNDARY)
    reviewed = ReviewerAgent().run(
        AgentInput(
            question="调薪幅度？",
            user_id=1,
            context={
                "plan": {"route": route},
                "data_result": data or {},
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "answer": output.answer,
                    "evidences": [],
                    "error_code": output.error_code,
                    "attempts": output.attempts,
                },
            },
        )
    )
    return reviewed.answer, reviewed.evidence[0]


@pytest.mark.parametrize(
    ("route", "data"), [("knowledge_only", None), ("hybrid", DATA)]
)
def test_the_asker_reads_the_names_and_the_report_does_not(route, data):
    answer, review = _review(route, data)
    # The year in the file name is no figure for the number check to reject.
    assert "在已检索的《2025年返利政策.md》中未找到" in answer
    assert all(
        review["answer_validation"][check]
        for check in ("schema_valid", "numbers_valid", "citations_valid")
    )
    report = json.dumps(review["report"], ensure_ascii=False)
    assert "返利政策" not in report
    # The question bank looks for these words among the limitations.
    assert "没有可引用的文档证据" in report


def test_a_wrong_figure_still_fails_the_number_check(monkeypatch):
    monkeypatch.setattr(
        "app.modules.reporting.reviewer_agent._format_data_result",
        lambda _data: "销售额为 999。",
    )
    _answer, review = _review("hybrid", DATA)
    assert review["answer_validation"]["numbers_valid"] is False


def test_the_review_model_is_not_sent_the_names():
    class Recorder(_Gateway):
        def chat(self, prompt, system_prompt=None, *, json_mode=False):
            self.prompt = prompt
            return super().chat(prompt, system_prompt, json_mode=json_mode)

    output = _ask(SILENT, BOUNDARY)
    gateway = Recorder(
        json.dumps({"verdict": "partial", "reason": "缺资料。", "limitations": ["无"]})
    )
    SemanticReviewService(gateway=gateway).review_evidence(
        question="原因？",
        plan={"route": "hybrid"},
        data_result=DATA,
        knowledge_result={"answer": output.answer, "attempts": output.attempts},
        report={"status": "partial"},
    )
    assert SILENT in gateway.prompt
    assert "返利政策" not in gateway.prompt
