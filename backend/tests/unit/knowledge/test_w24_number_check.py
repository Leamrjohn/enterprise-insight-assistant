"""W2-4 in the Knowledge agents: rewrite once, then drop the sentence, not the answer."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from app.core.config.settings import get_settings
from app.core.exceptions import PermanentModelError
from app.core.gateway.base import ModelGateway, ToolCall, ToolChatResponse
from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.analysis.tool_protocol import Tool, ToolOutput
from app.modules.knowledge import agent as agent_module
from app.modules.knowledge import number_check
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.knowledge.tool_agent import (
    KNOWLEDGE_TOOL_SPECS,
    QUOTED_TOOL_SPECS,
    ToolCallingKnowledgeAgent,
)
from app.modules.reporting.placeholders import fact_figures
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import has_gaps
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.runtime.model_governance import ModelCallCancelled
from app.modules.runtime.prompts import get_prompt_registry
from app.modules.runtime.tool_loop import LoopLimits
from app.modules.workflow.orchestration import nodes

DATA = {
    "status": "ready",
    "evidence": [
        {"purpose": "x", "sql": "s", "columns": ["销售额"], "rows": [[1280000]]}
    ],
}
FACTS = [
    {
        "fact_id": "fact-1",
        "statement": "已授权经营数据：销售额为1280000。",
        "data_evidence_ids": ["data-1"],
    }
]
PASSAGE = "退货须在30天内提出，费用上限5千元。超过三成须主管审批。"
QUOTE = {"chunk_id": 7, "quote": PASSAGE}


def _evidence(chunk_id=7, content=PASSAGE):
    return {"chunk_id": chunk_id, "document_id": 1, "content": content, "score": 0.9}


class _Rag(Tool):
    name = "rag_search"
    description = "d"

    def __init__(self, evidences):
        self.evidences = evidences

    def execute(self, input):
        return ToolOutput(
            success=True,
            data={
                "status": "ready",
                "evidences": self.evidences,
                "system_prompt": "s",
                "user_prompt": "u",
                "allowed_chunk_ids": [e["chunk_id"] for e in self.evidences],
            },
        )


class _Gateway(ModelGateway):
    def __init__(self, *responses, tools=()):
        self.responses = list(responses)
        self.tools = list(tools)
        self.calls = []
        self.specs = None

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        self.calls.append((system_prompt, prompt))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return json.dumps(response, ensure_ascii=False)

    def chat_with_tools(self, messages, tools, **_kwargs):
        self.calls.append((messages[0]["content"], messages[1]["content"]))
        self.specs = tools
        return self.tools.pop(0)

    def count_tokens(self, text):
        return len(text)


def _answer(text, *quotes):
    return {"answer": text, "citations": list(quotes) or [QUOTE]}


def _support(*items):
    return {
        "verdicts": [
            {"index": index, "verdict": verdict, "chunk_ids": chunks}
            for index, (verdict, chunks) in enumerate(items)
        ]
    }


def _run(*responses, evidences=None, on=True, support=True, question="退货怎么规定？"):
    gateway = _Gateway(*responses)
    output = KnowledgeAgent(
        rag_tool=_Rag(evidences or [_evidence()]),
        gateway=gateway,
        support_check=support,
    ).run(
        AgentInput(
            question=question,
            user_id=7,
            context={
                "confirmed_facts": FACTS,
                "figures": fact_figures(DATA) if on else None,
            },
        )
    )
    return output, gateway.calls


def test_a_good_answer_costs_no_extra_call_and_shows_the_figure():
    output, calls = _run(
        _answer("销售额为{{fact-1.1}}元。退货须在30天内提出。"),
        _support(("data_fact", []), ("supported", [7])),
    )
    assert output.answer == "销售额为1280000元。退货须在30天内提出。"
    assert len(calls) == 2
    assert "sentences_removed" not in output.attempts
    assert "销售额为1280000{{fact-1.1}}。" in calls[0][1]
    assert get_prompt_registry().text("knowledge.number_rule") in calls[0][0]


def test_a_wrong_number_is_rewritten_once():
    output, calls = _run(
        _answer("退货须在60天内提出。1. 费用上限5千人。"),
        {
            "sentences": [
                {"index": 0, "text": "退货须在30天内提出"},
                {"index": 1, "text": "费用上限5千元。"},
            ]
        },
        _support(("supported", [7]), ("supported", [7])),
    )
    assert output.answer == "退货须在30天内提出。费用上限5千元。"
    sent = json.loads(calls[1][1])
    assert [item["index"] for item in sent["sentences"]] == [0, 1]
    assert "60天" in sent["sentences"][0]["problems"][0]


@pytest.mark.parametrize(
    "rewrite",
    [
        {"sentences": [{"index": 1, "text": "超过四成须审批。"}]},
        {"sentences": []},
        "not what was asked for",
        PermanentModelError("down"),
    ],
)
def test_a_sentence_that_stays_wrong_goes_and_the_report_says_so(rewrite):
    output, _ = _run(
        _answer("退货须在30天内提出。超过五成须审批。"),
        rewrite,
        _support(("supported", [7])),
    )
    assert output.answer == "退货须在30天内提出。"
    assert output.attempts["sentences_removed"] == 1
    review = ReviewerAgent(citation_validator=lambda *_a, **_k: (True, [])).run(
        AgentInput(
            question="退货怎么规定？",
            user_id=7,
            context={
                "plan": {"route": "hybrid"},
                "data_result": DATA,
                "knowledge_result": {
                    "status": "ready",
                    "answer": output.answer,
                    "evidences": output.evidence,
                    "attempts": output.attempts,
                },
            },
        )
    )
    checks = review.evidence[0]["answer_validation"]
    assert checks["numbers_valid"] and checks["citations_valid"]
    report = review.evidence[0]["report"]
    assert has_gaps(report["limitations"])
    assert "document_sentences_removed" in [i["code"] for i in report["limitations"]]


def test_without_budget_nothing_is_rewritten(monkeypatch):
    asked = []
    monkeypatch.setattr(
        number_check, "retry_round_fits", lambda *needed: asked.append(needed)
    )
    output, calls = _run(
        _answer("退货须在30天内提出。超过五成须审批。"),
        _support(("supported", [7])),
    )
    assert output.answer == "退货须在30天内提出。" and len(calls) == 2
    # The rewrite must leave room for the support check and the evidence review.
    assert asked == [({"knowledge": 2, "reviewer": 1}, 9_600)]


def test_a_cancelled_task_is_not_swallowed():
    with pytest.raises(ModelCallCancelled):
        _run(_answer("超过五成须审批。"), ModelCallCancelled("stop"))


def test_a_made_up_quote_backs_nothing():
    output, _ = _run(
        _answer("退货须在60天内提出。", {"chunk_id": 7, "quote": "60天内提出"}),
        {"sentences": []},
    )
    assert output.error_code == "knowledge_no_supported_claim"
    assert output.evidence == []


def test_a_written_citation_costs_only_its_sentence():
    output, _ = _run(
        _answer("退货须在30天内提出。费用上限5千元（来源：99）。"),
        {"sentences": []},
        _support(("supported", [7])),
    )
    assert output.answer == "退货须在30天内提出。"


def test_the_final_citation_must_state_the_number_itself():
    other = _evidence(8, "退货须经主管审批。")
    output, _ = _run(
        _answer("退货须在30天内提出。费用上限5千元。"),
        _support(("supported", [7]), ("supported", [8])),
        evidences=[_evidence(), other],
    )
    assert output.answer == "退货须在30天内提出。"
    assert [item["chunk_id"] for item in output.evidence] == [7]
    assert output.attempts["sentences_removed"] == 1


def test_the_check_may_choose_another_passage_that_says_the_same():
    output, _ = _run(
        _answer("退货须在30天内提出。"),
        _support(("supported", [8])),
        evidences=[_evidence(), _evidence(8, "须在30天内提出退货。")],
    )
    assert output.answer and [e["chunk_id"] for e in output.evidence] == [8]


def test_a_year_from_the_question_backs_silence_but_no_claim():
    question = "2024年退货怎么规定？"
    whole = {
        **_evidence(),
        "source": {
            "content_sha256": hashlib.sha256(PASSAGE.encode()).hexdigest(),
            "document_name": "制度",
        },
    }
    silent, _ = _run(
        _answer("资料未说明2024年的规定。"),
        _support(("boundary", [])),
        question=question,
        evidences=[whole],
    )
    assert silent.error_code == "knowledge_confirmed_none"
    # With a sentence removed, the rest does not show that nothing was found.
    less, _ = _run(
        _answer("资料未说明2024年的规定。超过五成须审批。"),
        {"sentences": []},
        _support(("boundary", [])),
        question=question,
        evidences=[whole],
    )
    assert less.error_code == "knowledge_no_supported_claim"
    claimed, _ = _run(
        _answer("2024年起退货须在30天内提出。"),
        _support(("supported", [7])),
        question=question,
    )
    assert claimed.error_code == "knowledge_no_supported_claim"


def test_the_final_check_also_runs_without_the_support_check():
    output, calls = _run(_answer("退货须在30天内提出。"), support=False)
    assert output.answer == "退货须在30天内提出。" and len(calls) == 1
    question = "2024年退货怎么规定？"
    output, _ = _run(
        _answer("2024年起退货须在30天内提出。费用上限5千元。"),
        support=False,
        question=question,
    )
    assert output.answer == "费用上限5千元。"


def test_switched_off_the_prompts_and_the_answer_are_the_old_ones():
    output, calls = _run(
        {"answer": "超过五成须审批。", "citations": [{"chunk_id": 7}]},
        _support(("supported", [7])),
        on=False,
    )
    assert output.answer == "超过五成须审批。"
    assert "占位符" not in "".join(calls[0])
    assert calls[0][0].startswith("s已确认经营事实")


def test_a_number_split_over_two_lines_is_not_published():
    output, _ = _run(
        _answer("费用上限5\n万元封顶。", {"chunk_id": 7, "quote": "上限5"}),
        _support(("supported", [7]), ("supported", [7])),
        evidences=[_evidence(content="费用上限5，")],
    )
    assert output.error_code == "knowledge_no_supported_claim"


def test_a_line_with_only_a_list_number_is_no_removed_sentence():
    output, calls = _run(
        _answer("1.\n退货须在30天内提出。"), _support(("supported", [7]))
    )
    assert output.answer == "退货须在30天内提出。"
    assert "sentences_removed" not in output.attempts and len(calls) == 2


def test_too_long_with_placeholders_the_answer_goes_without_figures(monkeypatch):
    build = SimpleNamespace(
        manifest=SimpleNamespace(policy="p", budget_tokens=1),
        tokens=2,
        verdict="reject",
    )

    def manifest(*, confirmed_facts, **_):
        if any("{{" in fact for fact in confirmed_facts):
            raise ContextBudgetExceeded(build)

    monkeypatch.setattr(agent_module, "answer_context_manifest", manifest)
    output, calls = _run(
        _answer("退货须在30天内提出。{{fact-1.1}}元。"),
        {"sentences": []},
        _support(("supported", [7])),
    )
    assert "{{fact-1.1}}" not in calls[0][1] and "1280000" in calls[0][1]
    assert output.answer == "退货须在30天内提出。"


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("node", ["knowledge", "reviewer"])
def test_the_switch_reaches_the_agents(monkeypatch, node, on):
    module = getattr(nodes, node)
    agent = {"knowledge": "KnowledgeAgent", "reviewer": "ReviewerAgent"}[node]
    seen = {}

    class _Agent:
        def __init__(self, **_kwargs):
            pass

        def run(self, input):
            seen.update(input.context)
            return AgentOutput(success=False, error="stop", error_code="stop")

    settings = get_settings().model_copy(update={"number_placeholders_enabled": on})
    monkeypatch.setattr(module, "runtime_settings", lambda: settings)
    monkeypatch.setattr(module, agent, _Agent)
    state = {
        "question": "退货怎么规定？",
        "user_id": 7,
        "company_id": 1,
        "data_result": DATA,
        "semantic_review_enabled": True,
        "routing_feedback": {},
    }
    if node == "knowledge":
        monkeypatch.setattr(module, "build_toolset", lambda *_: None)
        module._knowledge_node(state)
        assert (seen["figures"] == fact_figures(DATA)) is on
    else:
        module._reviewer_node(state)
        assert seen["number_placeholders_enabled"] is on


def _tool_run(answer, on):
    gateway = _Gateway(
        _support(("supported", [7])),
        tools=[
            ToolChatResponse(
                None, (ToolCall("c", "submit_answer", json.dumps(answer)),)
            )
        ],
    )
    output = ToolCallingKnowledgeAgent(
        rag_tool=_Rag([_evidence()]),
        gateway=gateway,
        support_check=True,
        limits=LoopLimits(max_rounds=2, max_tool_calls=2),
    ).run(
        AgentInput(
            question="退货怎么规定？",
            user_id=7,
            context={"figures": fact_figures({}) if on else None},
        )
    )
    return output, gateway


def test_the_tool_route_asks_for_quotes_only_when_switched_on():
    output, gateway = _tool_run(_answer("退货须在30天内提出。"), on=True)
    assert output.answer == "退货须在30天内提出。"
    assert "占位符" in gateway.calls[0][0]
    schemas = json.dumps([spec.to_openai() for spec in QUOTED_TOOL_SPECS])
    assert '"quote"' in schemas
    _, gateway = _tool_run(
        {"answer": "退货须在30天内提出。", "citations": [{"chunk_id": 7}]}, on=False
    )
    assert "占位符" not in gateway.calls[0][0]
    assert '"quote"' not in json.dumps(
        [spec.to_openai() for spec in KNOWLEDGE_TOOL_SPECS]
    )
