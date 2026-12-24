"""W2-3: a model proposes causes and open questions; code checks each one, the review
can only lower them, and whatever goes wrong leaves the answer as it was without them."""

import json
from types import SimpleNamespace

import pytest
from app.core.exceptions import PermanentModelError
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting import reviewer_agent
from app.modules.reporting.composer import compose_report
from app.modules.reporting.inference import InferenceDraft, attach_inferences
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.reporting.validation import validate_report
from app.modules.reviews.service import human_review_reason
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
    "statement": "华东对少数客户依赖较高",
    "reasoning": "华东销售额 300.5 明显高于其他区域",
    "fact_ids": ["fact-1"],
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
    route="data_only",
    knowledge=None,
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
                "knowledge_result": knowledge or {},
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
        "data",
        False,
    )
    # The review said high; figures alone never carry a cause that far.
    assert cause.support_level == "medium"
    [direction] = run.report.recommendations
    assert direction.kind == "direction"
    assert direction.basis_hypothesis_ids == ["inference-1"]
    assert run.report.status == "completed"
    assert (
        "可能原因（待核验，支持度：中，仅依据数据）：华东对少数客户依赖" in run.answer
    )
    assert "文档" not in run.report.executive_summary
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
        _draft([{**CAUSE, "citation_chunk_ids": [42]}]),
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
    report = compose_report(data_result=DATA, knowledge_result={}, route="data_only")
    left = attach_inferences(
        report, InferenceDraft(**_draft(directions=[{**DIRECTION, **bad}, DIRECTION]))
    )
    assert len(left.hypotheses) == len(left.recommendations) == 1


def test_a_direction_may_ask_to_unify_a_definition():
    report = compose_report(data_result=DATA, knowledge_result={}, route="data_only")
    action = "把各区域口径统一成含税后再比较"
    left = attach_inferences(
        report, InferenceDraft(**_draft(directions=[{**DIRECTION, "action": action}]))
    )
    assert left.recommendations[0].action == action


def test_a_contradicted_cause_goes_with_what_rests_on_it_and_the_data_stays():
    second = {**CAUSE, "ref": "H2", "statement": "华东客户更多"}
    run = _run(
        _draft([CAUSE, second], [DIRECTION, {**DIRECTION, "basis": ["H2"]}]),
        _review(
            _judge("inference-1", "contradicted"),
            _judge("inference-2", "weak"),
            _judge("direction-1"),
            _judge("direction-2"),
        ),
    )
    [cause] = run.report.hypotheses
    assert (cause.hypothesis_id, cause.support_level) == ("inference-2", "medium")
    assert [r.recommendation_id for r in run.report.recommendations] == ["direction-2"]
    assert run.report.confirmed_facts and "300.5" in run.answer
    assert CAUSE["statement"] not in run.answer
    assert "inference_contradicted" in {item.code for item in run.report.limitations}
    assert run.report.status == "partial"


def test_an_irrelevant_cause_is_dropped_without_a_word():
    run = _run(_draft(), _review(_judge("inference-1", "irrelevant")))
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
def test_a_cause_nobody_judged_stays_marked_and_directions_go(second):
    run = _run(_draft(), second)
    [cause] = run.report.hypotheses
    assert (cause.unverified, cause.support_level) == (True, "low")
    assert run.report.recommendations == []
    assert run.report.status == "partial"
    codes = [item.code for item in run.report.limitations]
    assert codes.count("hypothesis_unverified") == 1
    assert "可能原因（未核验，仅依据数据）：" in run.answer


def test_a_spent_budget_still_stops_a_task_with_the_flag_off():
    with pytest.raises(ModelBudgetExceeded):
        _run(ModelBudgetExceeded("cost"), enabled=False)


def test_the_writer_waits_when_the_budget_only_covers_the_review(monkeypatch):
    monkeypatch.setattr(reviewer_agent, "retry_round_fits", lambda *_a: False)
    run = _run(_review())
    assert len(run.calls) == 1 and run.report.hypotheses == []


def test_silent_documents_still_leave_a_cause_from_the_figures():
    run = _run(_draft(), BOTH_FINE, route="hybrid", knowledge=SILENT)
    assert "无法根据现有文档说明原因" in run.answer
    assert "仅依据数据）：" in run.answer
    assert len(run.report.hypotheses) == 1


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


def test_an_unreviewed_document_cause_and_a_written_one_share_one_limitation():
    run = _run(
        _draft(), PermanentModelError("down"), route="hybrid", knowledge=KNOWLEDGE
    )
    assert [item.hypothesis_id for item in run.report.hypotheses] == [
        "hypothesis-1",
        "inference-1",
    ]
    codes = [item.code for item in run.report.limitations]
    assert codes.count("hypothesis_unverified") == 1
