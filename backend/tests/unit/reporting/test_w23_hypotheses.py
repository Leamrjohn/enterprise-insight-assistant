"""W2-3: a cause may rest on facts alone, stays when no review took place (marked so),
and takes the directions that rest on it with it when it is removed."""

import pytest
from app.core.exceptions import PermanentModelError
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.composer import with_hypotheses
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import (
    FinalAnalysisReport,
    Hypothesis,
    Recommendation,
)
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reporting.validation import validate_report
from app.modules.reviews.service import human_review_reason
from app.tool_service.history import _render
from pydantic import ValidationError

ANSWER = "重点客户合同到期后尚未续约。"
DATA = {
    "status": "ready",
    "evidence": [{"purpose": "销售额", "columns": ["销售额"], "rows": [[1847604.72]]}],
}


class _Reviewer:
    def __init__(self, outcome):
        self.outcome = outcome

    def review_evidence(self, **_kwargs):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


DOWN = PermanentModelError("down")


def _run(
    outcome=DOWN,
    *,
    enabled=True,
    depth="diagnostic",
    checked=True,
    answer=ANSWER,
    citations_valid=True,
    intent=None,
):
    output = ReviewerAgent(
        _Reviewer(outcome),
        citation_validator=lambda *_a, **_k: (citations_valid, []),
    ).run(
        AgentInput(
            question="华东区销售额为什么下降？",
            user_id=7,
            context={
                "semantic_review_enabled": enabled,
                "plan": {"route": "hybrid", "analysis_depth": depth, "intent": intent},
                "data_result": DATA,
                "knowledge_result": {
                    "status": "ready",
                    "answer": answer,
                    "evidences": [
                        {"chunk_id": 42, "document_id": 9, "content": ANSWER}
                    ],
                    "attempts": {"support_checked": True} if checked else {},
                },
            },
        )
    )
    metadata = output.evidence[0]
    return output.answer, validate_report(metadata["report"]), metadata


@pytest.mark.parametrize("enabled", [True, False])
def test_a_cause_nobody_reviewed_stays_and_says_so(enabled):
    answer, report, metadata = _run(enabled=enabled)
    [hypothesis] = report.hypotheses
    assert hypothesis.unverified
    assert (hypothesis.verdict, hypothesis.support_level) == (None, "low")
    assert hypothesis.basis == "data_document"
    assert not report.complete and metadata["review_status"] == "partial"
    assert "hypothesis_unverified" in {item.code for item in report.limitations}
    # The same words are not also listed as a confirmed document finding.
    assert report.document_findings == []
    assert report.document_citations and report.confirmed_facts
    assert f"可能原因（未核验）：{ANSWER}" in answer
    assert "1847604.72" in answer and "[引用:42]" in answer


@pytest.mark.parametrize(
    "change",
    [
        {"depth": "point"},
        {"checked": False},
        {"answer": "销售额下降了 37%。"},
        {"citations_valid": False},
        {"intent": {"kind": "document_question"}},
        {
            "outcome": EvidenceSemanticReview(
                verdict="partial", reason="只支持一部分。", hypothesis_verdict="none"
            )
        },
    ],
)
def test_otherwise_an_unreviewed_cause_is_dropped_and_the_data_stays(change):
    answer, report, _ = _run(**change)
    assert report.hypotheses == []
    assert report.document_citations == []
    assert report.confirmed_facts
    assert "1847604.72" in answer
    assert "可能原因" not in answer


def _report(hypotheses, recommendations):
    return {
        "executive_summary": "销售下降。",
        "confirmed_facts": [
            {
                "fact_id": "fact-1",
                "statement": "销售下降。",
                "data_evidence_ids": ["data-1"],
            }
        ],
        "hypotheses": hypotheses,
        "recommendations": recommendations,
        "data_evidence": [{"evidence_id": "data-1", "purpose": "查询"}],
        "limitations": [{"code": "x", "message": "有限。", "next_step": "补充。"}],
    }


def _hypothesis(number, **extra):
    return {
        "hypothesis_id": f"hypothesis-{number}",
        "statement": "客户集中度过高。",
        "related_fact_ids": ["fact-1"],
        "support_level": "low",
        **extra,
    }


def _direction(number, **extra):
    return {
        "recommendation_id": f"direction-{number}",
        "priority": "medium",
        "kind": "direction",
        "action": "核对大客户的续约进度",
        "rationale": "续约可能影响销售额",
        "verification_metric": "按客户比较续约前后的销售额",
        "basis_fact_ids": ["fact-1"],
        **extra,
    }


def test_a_hypothesis_may_rest_on_facts_alone_but_never_on_nothing():
    assert validate_report(_report([_hypothesis(1)], [])).hypotheses[0].basis == "data"
    with pytest.raises(ValidationError):
        Hypothesis.model_validate(_hypothesis(1, related_fact_ids=[]))
    with pytest.raises(ValidationError):
        Hypothesis.model_validate(_hypothesis(1, unverified=True, verdict="supported"))


@pytest.mark.parametrize(
    "change",
    [
        {"verification_metric": None},
        {"verification_metric": " "},
        {"action": "核对 3 个大客户"},
        {"rationale": "续约减少可能使销售额下降两成"},
        {"rationale": "占销售额的百分之八"},
        {"verification_metric": "比较续约客户是否翻了三倍"},
        {"basis_fact_ids": []},
    ],
)
def test_a_direction_needs_a_basis_a_method_and_no_numbers(change):
    with pytest.raises(ValidationError):
        Recommendation.model_validate(_direction(1, **change))


def test_a_direction_may_speak_of_unified_costs():
    Recommendation.model_validate(_direction(1, action="统一成本口径后再比较"))


@pytest.mark.parametrize(
    ("policy", "reason"),
    [("strict", "review_policy_strict"), ("auto", None), ("off", None)],
)
def test_a_direction_alone_is_held_by_strict_review_too(policy, reason):
    report = validate_report(_report([], [_direction(1)]))
    assert reason == human_review_reason(
        report,
        review_policy=policy,
        render_mode="answer",
        suspected_data_present=False,
    )


def test_removing_a_hypothesis_removes_what_rests_on_it():
    report = FinalAnalysisReport.model_validate(
        _report(
            [_hypothesis(1), _hypothesis(2)],
            [
                _direction(1),
                _direction(2, basis_hypothesis_ids=["hypothesis-1"]),
                _direction(3, basis_hypothesis_ids=["hypothesis-2"]),
            ],
        )
    )
    left = report.model_copy(update=with_hypotheses(report, report.hypotheses[1:]))
    assert [item.recommendation_id for item in left.recommendations] == [
        "direction-1",
        "direction-3",
    ]
    validate_report(left.model_dump(mode="json"))
    none = report.model_copy(update=with_hypotheses(report, []))
    assert [item.recommendation_id for item in none.recommendations] == ["direction-1"]
    validate_report(none.model_dump(mode="json"))


def test_the_export_lists_directions_apart_with_their_method():
    text = _render(_report([_hypothesis(1)], [_direction(1)]))
    assert "待验证方向：\n- 核对大客户的续约进度（验证方法：按客户比较" in text
    assert "建议：" not in text


def test_the_export_marks_an_unverified_cause_whose_words_do_not():
    marked = "- 大客户未续约。（未核验）"
    plain = _hypothesis(1, statement="大客户未续约。", unverified=True)
    assert marked in _render(_report([plain], []))
    labelled = {**plain, "statement": "可能原因（未核验）：大客户未续约。"}
    assert _render(_report([labelled], [])).count("未核验") == 1
