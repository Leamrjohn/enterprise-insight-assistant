"""W2-3: a model proposes causes and open questions; code checks each one, the review
can only lower them, and whatever goes wrong leaves the answer as it was without them."""

import json
from types import SimpleNamespace

import pytest
from app.core.exceptions import PermanentModelError
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting import reviewer_agent
from app.modules.reporting.composer import compose_report
from app.modules.reporting.inference import (
    InferenceDraft,
    attach_inferences,
    lacks_an_asked_month,
)
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import ConfirmedFact
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.reporting.validation import validate_report
from app.modules.reviews.service import human_review_reason
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.runtime.model_governance import ModelBudgetExceeded

PASSAGE = "重点客户合同到期后尚未续约，影响 3 个区域。"
DATA = {
    "status": "ready",
    "evidence": [
        {
            "purpose": "销售额",
            "columns": ["区域", "销售额"],
            "rows": [["华东", 300.5], ["华北", 100]],
        }
    ],
}
KNOWLEDGE = {
    "status": "ready",
    "answer": "重点客户合同到期后尚未续约。",
    "evidences": [{"chunk_id": 42, "document_id": 9, "content": PASSAGE}],
    "attempts": {"support_checked": True},
}
SILENT = {"status": "insufficient_evidence", "answer": "", "evidences": []}
CAUSE = {
    "ref": "H1",
    "statement": "华东可能对少数客户依赖较高",
    "reasoning": "华东销售额 300.5 明显高于其他区域",
    "fact_ids": ["fact-1"],
    "citation_chunk_ids": [42],
}
DIRECTION = {
    "action": "核对华东大客户的采购变化",
    "rationale": "依赖少数客户时波动更大",
    "method": "按客户比较前后两期的销售额",
    "basis": ["H1"],
}


def _review(*inference_reviews, **extra):
    return {
        "verdict": "supported",
        "reason": "证据支持。",
        "hypothesis_verdict": "none",
        "inference_reviews": list(inference_reviews),
        **extra,
    }


def _judge(identifier, verdict="supported", level="high"):
    return {"id": identifier, "verdict": verdict, "support_level": level}


BOTH_FINE = _review(_judge("inference-1"), _judge("direction-1"))


class _Gateway:
    """Answers in order; an exception is raised instead."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        self.calls.append((system_prompt, json.loads(prompt)))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, str) else json.dumps(response)


def _run(
    *responses,
    enabled=True,
    route="hybrid",
    knowledge=KNOWLEDGE,
    depth="diagnostic",
    data=DATA,
):
    gateway = _Gateway(*responses)
    output = ReviewerAgent(
        SemanticReviewService(gateway=gateway, sleeper=lambda _: None),
        citation_validator=lambda *_a, **_k: (True, []),
    ).run(
        AgentInput(
            question="华东区销售额为什么变化？",
            user_id=7,
            context={
                "semantic_review_enabled": True,
                "inference_writer_enabled": enabled,
                "plan": {"route": route, "analysis_depth": depth},
                "data_result": data,
                "knowledge_result": knowledge,
            },
        )
    )
    report = validate_report(output.evidence[0]["report"], allowed_chunk_ids={42})
    return SimpleNamespace(answer=output.answer, report=report, calls=gateway.calls)


def _draft(hypotheses=(CAUSE,), directions=(DIRECTION,)):
    return {"hypotheses": list(hypotheses), "directions": list(directions)}


def test_a_reviewed_cause_and_its_direction_are_published():
    run = _run(_draft(), BOTH_FINE)
    [cause] = run.report.hypotheses
    assert (cause.hypothesis_id, cause.basis, cause.unverified) == (
        "inference-1",
        "data_document",
        False,
    )
    [direction] = run.report.recommendations
    assert direction.kind == "direction"
    assert direction.basis_hypothesis_ids == ["inference-1"]
    assert run.report.complete
    assert "可能原因（待核验，支持度：高）：华东可能对少数客户依赖" in run.answer
    # A direction is only in the structured report.
    assert DIRECTION["action"] not in run.answer + run.report.executive_summary
    # Strict review still holds a report with causes.
    assert (
        human_review_reason(
            run.report,
            review_policy="strict",
            render_mode="answer",
            suspected_data_present=False,
        )
        == "review_policy_strict"
    )


def test_a_cause_that_cites_a_passage_may_be_well_supported():
    run = _run(
        _draft(),
        _review(_judge("inference-1"), hypothesis_verdict="supported"),
        route="hybrid",
        knowledge=KNOWLEDGE,
    )
    legacy, cause = run.report.hypotheses
    assert legacy.hypothesis_id == "hypothesis-1"
    assert (cause.basis, cause.support_level) == ("data_document", "high")
    assert "[引用:42]" in run.answer


def test_the_flag_off_changes_no_call_and_no_answer():
    plain = _review()
    off = _run(plain, enabled=False)
    [(system, payload)] = off.calls
    assert "inference_reviews" not in system and "inferences" not in payload
    assert off.report.hypotheses == []
    # And a question that asks for no cause is the same with the flag on.
    point = _run(plain, depth="point")
    assert [call[0] for call in point.calls] == [system]


@pytest.mark.parametrize(("start", "calls"), [("2025-05-01", 2), ("2025-04-01", 1)])
def test_nothing_is_written_when_a_month_in_the_range_has_no_records(start, calls):
    # #444: asked about June against April, the model explained a fall from May.
    data = {
        "status": "ready",
        "evidence": [
            {
                "sql": "SELECT to_char(r.return_date, 'YYYY-MM') AS month,"
                " SUM(r.refund_amount) AS refund FROM returns r"
                f" WHERE r.return_date >= '{start}' AND r.return_date < '2025-07-01'"
                " GROUP BY 1",
                "columns": ["月份", "退款金额"],
                "rows": [["2025-05", 65901], ["2025-06", 13563]],
            }
        ],
    }
    responses = [_draft(directions=[]), _review(_judge("inference-1"))][-calls:]
    run = _run(*responses, data=data)
    assert len(run.calls) == calls
    assert run.report.recommendations == []


@pytest.mark.parametrize(
    ("question", "statements", "lacks"),
    [
        # The SQL was too complex for code to see which months it covers.
        ("2025年6月和4月相比", ["月份为2025年6月，退款金额为135.00"], True),
        ("2025年6月和4月相比", ["月份为2025-05", "月份为2025-06"], True),
        ("2025年6月和4月相比", ["2025年4月为0", "2025-06-01为135"], False),
        ("2025年12月比11月", ["月份为2025-11", "月份为2025-12"], False),
        ("2025年上半年各月", ["月份为2025-01"], False),
        # No month named, or only something that looks like one.
        ("2025年8月为什么下降", ["华东区销售额为1847604.72"], False),
        ("2025年8月为什么下降", ["单号为2025-0812"], False),
    ],
)
def test_a_month_asked_about_but_not_in_the_results(question, statements, lacks):
    facts = [
        ConfirmedFact(
            fact_id=f"fact-{index}", statement=text, data_evidence_ids=["data-1"]
        )
        for index, text in enumerate(statements, start=1)
    ]
    assert lacks_an_asked_month(question, facts) is lacks


def test_the_review_sees_the_report_without_what_was_proposed():
    run = _run(_draft(), BOTH_FINE)
    review = run.calls[1][1]
    assert [item["id"] for item in review["inferences"]] == [
        "inference-1",
        "direction-1",
    ]
    assert not review["deterministic_report"].get("hypotheses")
    assert not review["deterministic_report"].get("recommendations")


@pytest.mark.parametrize(
    "first",
    [
        PermanentModelError("down"),
        ModelBudgetExceeded("cost"),
        "not json",
        {"hypotheses": "none"},
        {"hypotheses": [], "directions": []},
        _draft([{**CAUSE, "fact_ids": ["fact-9"]}]),
    ],
)
def test_a_writer_that_fails_leaves_the_answer_as_without_it(first):
    run = _run(first, _review())
    without = _run(_review(), enabled=False)
    assert (run.answer, run.report) == (without.answer, without.report)


@pytest.mark.parametrize(
    "bad",
    [
        {"fact_ids": []},
        {"fact_ids": ["fact-1", "fact-9"]},
        {"citation_chunk_ids": [7]},
        # In the results, but not in the fact it cites.
        {"statement": "华北只有 100"},
        {"reasoning": "占比约 75%"},
        {"reasoning": "华东约占三成"},
        {"reasoning": "华东占百分之三十"},
        {"statement": "客户没有续约 [引用:42]"},
        {"statement": "长" * 201},
    ],
)
def test_a_bad_cause_goes_alone_and_takes_its_direction(bad):
    good = {**CAUSE, "ref": "H2"}
    other = {**DIRECTION, "basis": ["fact-1"]}
    run = _run(
        _draft([{**CAUSE, **bad}, good], [DIRECTION, other]),
        _review(_judge("inference-1"), _judge("direction-1")),
    )
    assert [item.statement for item in run.report.hypotheses] == [CAUSE["statement"]]
    [direction] = run.report.recommendations
    assert direction.basis_fact_ids == ["fact-1"]


@pytest.mark.parametrize(
    "bad",
    [
        {"method": ""},
        {"basis": []},
        {"basis": ["H9"]},
        {"action": "核对 3 个客户"},
        {"rationale": "三分之一的销售额来自大客户"},
        {"rationale": "可能少了五千万元"},
        {"action": "见 [引用:42]"},
    ],
)
def test_a_bad_direction_costs_only_itself(bad):
    report = compose_report(
        data_result=DATA, knowledge_result=KNOWLEDGE, route="hybrid"
    )
    left = attach_inferences(
        report, InferenceDraft(**_draft(directions=[{**DIRECTION, **bad}, DIRECTION]))
    )
    assert len(left.hypotheses) == len(left.recommendations) == 1


@pytest.mark.parametrize(
    "action",
    ["把各区域口径统一成含税后再比较", "比较各部分之间的单一元素成本"],
)
def test_a_direction_may_use_words_that_only_look_like_amounts(action):
    report = compose_report(
        data_result=DATA, knowledge_result=KNOWLEDGE, route="hybrid"
    )
    left = attach_inferences(
        report, InferenceDraft(**_draft(directions=[{**DIRECTION, "action": action}]))
    )
    assert left.recommendations[0].action == action


def test_a_contradicted_cause_goes_with_what_rests_on_it_and_the_data_stays():
    second = {**CAUSE, "ref": "H2", "statement": "华东客户可能更多"}
    run = _run(
        _draft([CAUSE, second], [DIRECTION, {**DIRECTION, "basis": ["H2"]}]),
        _review(
            _judge("inference-1", "contradicted"),
            _judge("inference-2", level="medium"),
            _judge("direction-1"),
            _judge("direction-2"),
        ),
    )
    [cause] = run.report.hypotheses
    assert (cause.hypothesis_id, cause.support_level) == ("inference-2", "medium")
    assert [r.recommendation_id for r in run.report.recommendations] == ["direction-2"]
    assert run.report.confirmed_facts and "300.5" in run.answer
    assert CAUSE["statement"] not in run.answer
    # The asker never saw it, so the answer is no less complete.
    assert run.report.complete


# "weak": other causes explain it as well, so it is still a guess (#290).
@pytest.mark.parametrize("verdict", ["weak", "irrelevant", "contradicted"])
def test_a_refused_cause_is_dropped_without_a_word(verdict):
    run = _run(_draft(), _review(_judge("inference-1", verdict)))
    without = _run(_review(), enabled=False)
    assert (run.answer, run.report) == (without.answer, without.report)


@pytest.mark.parametrize(
    "second",
    [
        PermanentModelError("down"),
        # The writer spent what the review needed.
        ModelBudgetExceeded("cost"),
        _review(),
        _review({"id": "inference-1", "verdict": "partly"}, "x"),
    ],
)
def test_what_nobody_judged_is_dropped_without_a_word(second):
    # Only the review can tell whether the passage states the cause.
    run = _run(_draft(), second)
    # A review that failed leaves the document's own cause, marked so, as before.
    assert not any(
        item.hypothesis_id.startswith("inference-") for item in run.report.hypotheses
    )
    assert run.report.recommendations == []
    assert CAUSE["statement"] not in run.answer
    assert run.report.confirmed_facts and "300.5" in run.answer


def test_a_spent_budget_still_stops_a_task_with_the_flag_off():
    with pytest.raises(ModelBudgetExceeded):
        _run(ModelBudgetExceeded("cost"), enabled=False)


def test_the_writer_waits_when_the_budget_only_covers_the_review(monkeypatch):
    monkeypatch.setattr(reviewer_agent, "extra_calls_fit", lambda *_a: False)
    run = _run(_review())
    assert len(run.calls) == 1 and run.report.hypotheses == []


UNCITED = {**CAUSE, "citation_chunk_ids": []}


@pytest.mark.parametrize(
    "guess",
    [UNCITED, {**CAUSE, "statement": "对少数客户依赖较高造成华东销售额变化"}],
)
def test_a_guess_is_not_published_and_what_to_check_about_it_is(guess):
    # #290: no passage behind it, or written as if it were proven.
    run = _run(_draft([guess]), _review(_judge("direction-1")))
    assert run.report.hypotheses == []
    [direction] = run.report.recommendations
    assert direction.basis_fact_ids == ["fact-1"]
    assert direction.basis_hypothesis_ids == []
    assert guess["statement"] not in run.answer + str(run.report)
    # The review never saw the guess either.
    assert [item["id"] for item in run.calls[1][1]["inferences"]] == ["direction-1"]


def test_silent_documents_leave_only_what_to_check():
    run = _run(_draft([UNCITED]), _review(_judge("direction-1")), knowledge=SILENT)
    assert "无法根据现有文档说明原因" in run.answer
    assert run.report.hypotheses == [] and len(run.report.recommendations) == 1


def test_figures_alone_leave_only_what_to_check_and_the_summary_says_so():
    run = _run(
        _draft([UNCITED]),
        _review(_judge("direction-1")),
        route="data_only",
        knowledge={},
    )
    assert run.report.complete and len(run.report.recommendations) == 1
    assert "原因还没有资料依据，已列出待验证方向" in run.report.executive_summary


@pytest.mark.parametrize(
    "reviews",
    [[], [_judge("direction-1", "irrelevant")], [_judge("direction-1", "weak")]],
)
def test_a_direction_alone_needs_the_review_to_find_it_relevant(reviews):
    run = _run(_draft([UNCITED]), _review(*reviews))
    without = _run(_review(), enabled=False)
    assert (run.answer, run.report) == (without.answer, without.report)


def test_no_direction_alone_stays_when_its_passages_are_no_longer_cited():
    run = _run(_draft([UNCITED]), _review(_judge("direction-1"), verdict="partial"))
    assert run.report.document_citations == [] == run.report.recommendations


def test_no_cause_stays_when_the_report_stops_citing_what_the_writer_read():
    # Without citations colleagues who may not read the document could open the
    # report, and the words may come from the passage.
    run = _run(
        _draft(),
        _review(_judge("inference-1"), verdict="partial"),
        route="hybrid",
        knowledge=KNOWLEDGE,
    )
    assert run.report.document_citations == []
    assert run.report.hypotheses == [] and CAUSE["statement"] not in run.answer


def test_an_unreviewed_document_cause_stays_marked_and_a_written_one_goes():
    run = _run(
        _draft(), PermanentModelError("down"), route="hybrid", knowledge=KNOWLEDGE
    )
    assert [item.hypothesis_id for item in run.report.hypotheses] == ["hypothesis-1"]
    codes = [item.code for item in run.report.limitations]
    assert codes.count("hypothesis_unverified") == 1


def test_a_chinese_amount_may_repeat_what_its_passage_says():
    knowledge = {
        **KNOWLEDGE,
        "evidences": [
            {"chunk_id": 42, "document_id": 9, "content": "重点客户约占三成。"}
        ],
    }
    report = compose_report(
        data_result=DATA, knowledge_result=knowledge, route="hybrid"
    )
    cause = {**CAUSE, "reasoning": "重点客户约占三成"}
    assert attach_inferences(report, InferenceDraft(hypotheses=[cause])).hypotheses


def test_a_cause_from_refuted_documents_does_not_come_back_unjudged():
    run = _run(
        _draft(),
        _review(hypothesis_verdict="contradicted", contradicted_answer_refs=["A2"]),
        route="hybrid",
        knowledge={**KNOWLEDGE, "answer": "合同已到期。销售额因此上升。"},
    )
    assert run.report.document_citations
    assert run.report.hypotheses == []


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
@pytest.mark.parametrize("size", [600, 1500, 2500, 3500, 4500, 6000])
def test_inferences_never_take_room_from_the_evidence(mode, size, monkeypatch):
    monkeypatch.setattr(get_settings(), "context_review_mode", mode)
    items = [
        {"id": f"inference-{n}", "statement": "原因" * 40, "reasoning": "依据" * 60}
        for n in range(6)
    ]

    def sent(**extra):
        gateway = _Gateway(_review())
        try:
            SemanticReviewService(gateway=gateway).review_evidence(
                question="为什么下降？",
                plan={},
                data_result=DATA,
                knowledge_result={
                    **KNOWLEDGE,
                    "evidences": [
                        {"chunk_id": 42, "content": "合同到期" * (size // 4)}
                    ],
                },
                report={},
                **extra,
            )
        except ContextBudgetExceeded:
            return None
        return gateway.calls[0]

    plain, extended = sent(), sent(inferences=items)
    assert (plain is None) == (extended is None)
    if plain:
        extended[1].pop("inferences", None)
        assert extended[1] == plain[1]
