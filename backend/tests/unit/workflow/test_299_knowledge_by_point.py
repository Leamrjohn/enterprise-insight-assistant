"""#299: documents are searched once per point, and the report says which points they
did not answer.  Models and searches are canned; the prompts and rules are real."""

import json
from types import SimpleNamespace

import pytest
from app.core.config.flags import FeatureFlags
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.knowledge.rag.engine import EVIDENCE_MAX_CHARS
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.runtime.tool_runtime import ToolRuntime
from app.modules.workflow.lifecycle.coverage import (
    coverage_by_point,
    with_unanswered_points,
)
from app.modules.workflow.orchestration.nodes import knowledge
from tests.unit.knowledge.test_support_check import _Gateway
from tests.unit.workflow.test_w25_coverage_opening import _saved

QUESTION = "2025年8月华东区销售额是多少，退货期限是几天，差旅住宿上限是多少？"
RETURNS, TRAVEL = "退货期限是几天", "差旅住宿上限是多少"
# The first point needs only data, so the documents' points are number 2 and 3.
POINTS = {2: RETURNS, 3: TRAVEL}
STATE_POINTS = [
    {"point": "2025年8月华东区销售额", "sources": ["data"]},
    {"point": RETURNS, "sources": ["knowledge"]},
    {"point": TRAVEL, "sources": ["knowledge"]},
]
SAID_RETURNS, SAID_TRAVEL = "退货期限为7天。", "住宿上限为520元。"


def _chunk(chunk_id: int, content: str, score: float = 0.9) -> dict:
    return {
        "chunk_id": chunk_id,
        "document_id": chunk_id,
        "content": content,
        "score": score,
        "rerank_score": score,
        "source": {"document_name": f"制度{chunk_id}"},
    }


FOUND = {RETURNS: [_chunk(1, SAID_RETURNS)], TRAVEL: [_chunk(2, SAID_TRAVEL)]}


class _Search(Tool):
    """Answers a search by its words; what it was not given, it does not find."""

    name = "rag_search"
    description = "canned"

    def __init__(self, found: dict, **notes) -> None:
        self.found, self.notes, self.calls = found, notes, []

    def execute(self, input: ToolInput) -> ToolOutput:
        self.calls.append(input.parameters)
        found = self.found.get(input.parameters["question"])
        if isinstance(found, ToolOutput):
            return found
        if not found:
            data = {"status": "insufficient_evidence", "answer": "无", "evidences": []}
            return ToolOutput(success=True, data={**data, **self.notes})
        return ToolOutput(
            success=True,
            data={
                "status": "ready",
                "evidences": found,
                "system_prompt": "s",
                "user_prompt": "u",
                "allowed_chunk_ids": [e["chunk_id"] for e in found],
                **self.notes,
            },
        )


def _answer(text: str, *chunks: int) -> str:
    return json.dumps(
        {"answer": text, "citations": [{"chunk_id": c} for c in chunks]},
        ensure_ascii=False,
    )


def _checked(*verdicts: dict) -> str:
    return json.dumps(
        {
            "verdicts": [
                {"index": index, "verdict": "supported", **verdict}
                for index, verdict in enumerate(verdicts)
            ]
        }
    )


BOTH = _answer(SAID_RETURNS + SAID_TRAVEL, 1, 2)
BOTH_CHECKED = _checked(
    {"chunk_ids": [1], "points": [2]}, {"chunk_ids": [2], "points": [3]}
)


def _run(found=FOUND, replies=(BOTH, BOTH_CHECKED), points=POINTS, check=True, **notes):
    search, gateway = _Search(found, **notes), _Gateway(*replies)
    output = KnowledgeAgent(rag_tool=search, gateway=gateway, support_check=check).run(
        AgentInput(
            question=QUESTION,
            user_id=1,
            context={
                "company_id": 3,
                "document_ids": [1, 2],
                "validity_window": ["2025-08-01", "2025-08-31"],
                **({"points": points} if points else {}),
            },
        )
    )
    return output, search, gateway


def _positions(output: AgentOutput) -> dict[int, list[str]]:
    return {
        point["position"]: [s["text"] for s in point["sentences"]]
        for point in (output.attempts or {})["points"]
    }


def test_each_point_is_searched_in_the_same_scope_for_the_same_two_model_calls():
    output, search, gateway = _run()
    assert [call.pop("question") for call in search.calls] == [RETURNS, TRAVEL]
    assert (
        search.calls
        == [
            {
                "company_id": 3,
                "document_ids": [1, 2],
                "validity_window": ["2025-08-01", "2025-08-31"],
            }
        ]
        * 2
    )
    assert len(gateway.prompts) == 2
    for prompt in gateway.prompts:
        assert QUESTION in prompt and f"2. {RETURNS}\n3. {TRAVEL}" in prompt
        assert SAID_RETURNS in prompt and SAID_TRAVEL in prompt
    assert [e["chunk_id"] for e in output.evidence] == [1, 2]
    assert _positions(output) == {2: [SAID_RETURNS], 3: [SAID_TRAVEL]}


def test_without_points_nothing_is_added():
    output, search, gateway = _run(
        found={QUESTION: FOUND[RETURNS]},
        replies=(_answer(SAID_RETURNS, 1), _checked({"chunk_ids": [1], "points": [2]})),
        points=None,
    )
    assert [call["question"] for call in search.calls] == [QUESTION]
    assert gateway.prompts[0] == "u"
    assert "points" not in gateway.prompts[1]
    assert "points" not in (output.attempts or {})


def test_a_point_with_many_passages_leaves_room_for_the_other():
    long = [_chunk(n, f"退货期限第{n}条。" + "甲" * 1300, 0.99) for n in (1, 3, 4)]
    travel = _chunk(2, SAID_TRAVEL + "乙" * 900)
    output, _, gateway = _run(found={RETURNS: long, TRAVEL: [travel]})
    # Whole, though every passage about returns scores higher.
    assert travel["content"] in gateway.prompts[0]
    # The rules, the question and the tags aside, no more is sent than for one search.
    assert sum(map(gateway.prompts[0].count, "甲乙")) < EVIDENCE_MAX_CHARS
    assert output.success


def test_a_passage_two_points_find_is_shown_once():
    shared = {RETURNS: FOUND[RETURNS], TRAVEL: [*FOUND[TRAVEL], *FOUND[RETURNS]]}
    _, _, gateway = _run(found=shared)
    assert gateway.prompts[0].count('chunk_id="1"') == 1


def test_a_failed_search_is_the_nodes_failure_before_any_model_call():
    down = ToolOutput(success=False, error="x", error_code="rag_search_unavailable")
    output, _, gateway = _run(found={**FOUND, TRAVEL: down})
    assert (output.success, output.error_code) == (False, "rag_search_unavailable")
    assert gateway.prompts == []


def test_nothing_found_for_any_point_is_insufficient_and_keeps_the_notes():
    output, search, gateway = _run(found={}, unindexed_document_ids=[9])
    assert (output.success, output.error_code) == (True, "insufficient_evidence")
    assert output.attempts == {"unindexed_document_ids": [9]}
    assert len(search.calls) == 2 and gateway.prompts == []


@pytest.mark.parametrize(("travel", "code"), [(True, "confirmed_none"), (False, "")])
def test_the_documents_are_silent_only_when_every_point_found_some(travel, code):
    silent = "资料未说明退货期限和住宿上限。"
    verdict = json.dumps({"verdicts": [{"index": 0, "verdict": "boundary"}]})
    found = {
        point: [{**chunks[0], "source": {"content_sha256": _sha(chunks[0])}}]
        for point, chunks in FOUND.items()
        if travel or point == RETURNS
    }
    output, _, _ = _run(found=found, replies=(_answer(silent, 1), verdict))
    assert output.error_code == f"knowledge_{code or 'no_supported_claim'}"


def _sha(evidence: dict) -> str:
    import hashlib

    return hashlib.sha256(evidence["content"].encode()).hexdigest()


@pytest.mark.parametrize("points", [None, "3", ["3"], [True], [7]])
def test_a_sentence_nobody_assigned_leaves_all_points_open(points):
    """Its point would look unanswered; the verdict itself stands."""
    checked = _checked(
        {"chunk_ids": [1], "points": [2]}, {"chunk_ids": [2], "points": points}
    )
    output, _, _ = _run(replies=(BOTH, checked))
    assert output.answer == SAID_RETURNS + SAID_TRAVEL
    assert "points" not in (output.attempts or {})


@pytest.mark.parametrize(
    ("replies", "check"), [((BOTH, "not json"), True), ((BOTH,), False)]
)
def test_without_a_finished_check_no_point_is_claimed(replies, check):
    output, _, _ = _run(replies=replies, check=check)
    assert output.evidence and "points" not in (output.attempts or {})


def test_only_a_sentence_that_stays_answers_its_point():
    checked = json.dumps(
        {
            "verdicts": [
                {"index": 0, "verdict": "supported", "chunk_ids": [1], "points": [2]},
                {"index": 1, "verdict": "unsupported", "points": [3]},
            ]
        }
    )
    output, _, _ = _run(replies=(BOTH, checked))
    assert _positions(output) == {2: [SAID_RETURNS], 3: []}


# --- which points the node hands over -------------------------------------------


class _Runtime:
    def __init__(self, left: int = 12, searches: int = 6) -> None:
        self.left, self.searches = left, searches

    def calls_left(self, tool_name=None) -> int:
        return self.searches if tool_name == "rag_search" else self.left


def _handed_over(monkeypatch, *, enabled=True, **state) -> dict:
    seen: dict = {}

    class Agent:
        def __init__(self, **_kwargs) -> None: ...

        def run(self, agent_input):
            seen.update(agent_input.context)
            return AgentOutput(success=True, answer="", evidence=[])

    settings = get_settings().model_copy(update={"knowledge_by_point_enabled": enabled})
    monkeypatch.setattr(knowledge, "runtime_settings", lambda: settings)
    monkeypatch.setattr(knowledge, "build_toolset", lambda *_args: None)
    monkeypatch.setattr(knowledge, "KnowledgeAgent", Agent)
    knowledge._knowledge_node(
        {
            "question": QUESTION,
            "user_id": 7,
            "company_id": 3,
            "plan": {"action": "analyze", "route": "hybrid"},
            "points": STATE_POINTS,
            "document_ids": [1, 2],
            "tool_runtime": _Runtime(),
            **state,
        }  # type: ignore[typeddict-item]
    )
    return seen


def test_the_switch_is_off_by_default(monkeypatch):
    assert FeatureFlags.model_fields["knowledge_by_point_enabled"].default is False
    assert "points" not in _handed_over(monkeypatch, enabled=False)


def test_the_node_hands_over_the_points_that_need_documents(monkeypatch):
    assert _handed_over(monkeypatch)["points"] == POINTS
    # Two searches left for the two retries, six calls for everything.
    assert _handed_over(monkeypatch, tool_runtime=_Runtime(8, 4))["points"] == POINTS
    assert _handed_over(monkeypatch, tool_runtime=None)["points"] == POINTS


@pytest.mark.parametrize(
    "state",
    [
        {"points": None},
        {"points": STATE_POINTS[:2]},
        {"document_ids": []},
        # After a first round that failed point by point, a retry asks once.
        {"tool_runtime": _Runtime(12, 3)},
        {"tool_runtime": _Runtime(7, 6)},
    ],
)
def test_otherwise_the_whole_question_is_searched(monkeypatch, state):
    assert "points" not in _handed_over(monkeypatch, **state)


def test_the_runtime_counts_one_tools_own_calls(monkeypatch):
    task = SimpleNamespace(
        tool_budget_snapshot={"max_calls": 12, "max_calls_per_tool": 6},
        tool_budget_usage={"calls": 5, "calls_by_tool": {"rag_search": 4}},
    )
    runtime = object.__new__(ToolRuntime)
    monkeypatch.setattr(runtime, "_task", lambda: task, raising=False)
    assert (runtime.calls_left(), runtime.calls_left("rag_search")) == (7, 2)
    assert runtime.calls_left("sql_query") == 6


# --- what the rows and the report say -------------------------------------------


def _report(statement: str, *chunks: int) -> dict:
    report = FinalAnalysisReport.model_validate(
        {
            "executive_summary": "结论。",
            "document_findings": [
                {
                    "finding_id": "k1",
                    "statement": statement,
                    "citation_chunk_ids": chunks,
                }
            ],
            "document_citations": [{"chunk_id": c, "excerpt": "原文"} for c in chunks],
        }
    )
    return report.model_dump(mode="json")


def _result(output: AgentOutput) -> dict:
    return {
        "plan": {"action": "analyze", "route": "knowledge_only"},
        "points": STATE_POINTS[1:],
        "knowledge_result": {"status": "ready", "attempts": output.attempts},
    }


def _rows(output: AgentOutput, report: dict) -> list[tuple]:
    rows = coverage_by_point(
        question=QUESTION,
        workflow_result=_result(output),
        report=FinalAnalysisReport.model_validate(report),
    )
    return [(row["position"], row["status"], row["reason_code"]) for row in rows]


@pytest.fixture
def both():
    return _run(points={1: RETURNS, 2: TRAVEL}, replies=(BOTH, _NUMBERED))[0]


_NUMBERED = _checked(
    {"chunk_ids": [1], "points": [1]}, {"chunk_ids": [2], "points": [2]}
)
EVIDENCE, OPEN = ("evidence", None), ("insufficient", "point_not_answered")


@pytest.mark.parametrize(
    ("report", "second"),
    [
        (_report(SAID_RETURNS + SAID_TRAVEL, 1, 2), EVIDENCE),
        # A review took the sentence out but left every citation.
        (_report(SAID_RETURNS, 1, 2), OPEN),
        # A review took the citation out but left the text.
        (_report(SAID_RETURNS + SAID_TRAVEL, 1), OPEN),
    ],
)
def test_a_point_counts_only_with_its_sentence_and_citation_in_the_report(
    both, report, second
):
    assert _rows(both, report) == [(1, *EVIDENCE), (2, *second)]


def test_an_answer_nobody_assigned_keeps_the_old_rows():
    output, _, _ = _run(replies=(BOTH, "not json"))
    rows = _rows(output, _report(SAID_RETURNS + SAID_TRAVEL, 1, 2))
    assert {row[1:] for row in rows} == {("evidence", "point_not_checked")}


def test_an_unanswered_point_makes_the_report_partial_without_its_words(both):
    def limits(report: dict) -> FinalAnalysisReport:
        validated = FinalAnalysisReport.model_validate(report)
        return with_unanswered_points(validated, _result(both))

    whole = limits(_report(SAID_RETURNS + SAID_TRAVEL, 1, 2))
    assert whole.complete and whole.limitations == []
    partial = limits(_report(SAID_RETURNS, 1))
    assert not partial.complete
    (gap,) = partial.limitations
    assert gap.code == "point_not_answered" and "1 个要点" in gap.message
    said = gap.message + gap.next_step
    assert RETURNS not in said and TRAVEL not in said


@pytest.mark.parametrize("answered", [True, False])
def test_the_saved_task_is_a_partial_answer(monkeypatch, answered):
    sentences = [{"text": SAID_RETURNS, "chunk_ids": [1]}]
    attempts = {
        "points": [
            {"position": 1, "sentences": sentences},
            {"position": 2, "sentences": sentences if answered else []},
        ]
    }
    saved = _saved(
        monkeypatch,
        _report(SAID_RETURNS, 1),
        route="knowledge_only",
        knowledge={"status": "ready", "attempts": attempts},
        points=STATE_POINTS[1:],
    )
    codes = [item["code"] for item in saved["report"]["limitations"]]
    assert codes == ([] if answered else ["point_not_answered"])
    kind = saved["answer_result"]["kind"]
    assert kind == ("full_answer" if answered else "partial_answer")
