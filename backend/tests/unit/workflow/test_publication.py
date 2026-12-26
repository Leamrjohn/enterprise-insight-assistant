import pytest
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.runtime.model_governance import MONTHLY_STOP_CODES
from app.modules.workflow.lifecycle.publication import decide_completion


def _report(**overrides: object) -> FinalAnalysisReport:
    values = {
        "executive_summary": "已完成。",
        "confirmed_facts": [
            {
                "fact_id": "fact-1",
                "statement": "销售额为 100。",
                "data_evidence_ids": ["data-1"],
            }
        ],
        "data_evidence": [
            {
                "evidence_id": "data-1",
                "purpose": "销售额",
                "columns": ["销售额"],
                "rows": [[100]],
            }
        ],
    }
    values.update(overrides)
    return FinalAnalysisReport.model_validate(values)


def test_direct_response_completes_without_claiming_a_report_was_published() -> None:
    decision = decide_completion(
        final_answer="我只处理经营问题。",
        terminal_outcome="scope_exit",
        review_status=None,
        report=None,
        company_id=1,
    )

    assert decision.task_status == "completed"
    assert decision.publication == "not_applicable"
    assert decision.report_location == "none"


def test_completed_report_is_published_when_no_human_review_is_required() -> None:
    decision = decide_completion(
        final_answer="已完成。",
        terminal_outcome=None,
        review_status="completed",
        report=_report(),
        company_id=1,
    )

    assert decision.task_status == "completed"
    assert decision.publication == "published"


_HYPOTHESIS = {
    "hypothesis_id": "hypothesis-1",
    "statement": "可能原因（待核验）。",
    "related_fact_ids": ["fact-1"],
    "citation_chunk_ids": [1],
    "support_level": "low",
}


def _causal_report() -> FinalAnalysisReport:
    return _report(
        hypotheses=[_HYPOTHESIS],
        document_citations=[{"chunk_id": 1, "excerpt": "线索。"}],
    )


def _decide(report: FinalAnalysisReport, **policy: object):
    return decide_completion(
        final_answer="回答。",
        terminal_outcome=None,
        review_status="completed",
        report=report,
        company_id=1,
        **policy,  # type: ignore[arg-type]
    )


def test_auto_policy_publishes_a_hypothesis_labelled_for_verification() -> None:
    # P0.5 (v3.1): a hypothesis alone no longer waits; it is published as 待核验.
    decision = _decide(_causal_report(), review_policy="auto", render_mode="report")

    assert decision.task_status == "completed"
    assert decision.publication == "published"


def test_strict_policy_holds_any_hypothesis_or_formal_report_for_review() -> None:
    with_hypothesis = _decide(
        _causal_report(), review_policy="strict", render_mode="answer"
    )
    formal_report = _decide(_report(), review_policy="strict", render_mode="report")
    plain_answer = _decide(_report(), review_policy="strict", render_mode="answer")

    for decision in (with_hypothesis, formal_report):
        assert decision.task_status == "awaiting_review"
        assert decision.publication == "awaiting_human_review"
        assert decision.report_location == "report_draft"
        assert decision.reason_code == "review_policy_strict"
    assert plain_answer.publication == "published"


def test_auto_policy_holds_a_formal_report_built_on_suspected_data() -> None:
    report_mode = _decide(
        _report(),
        review_policy="auto",
        render_mode="report",
        suspected_data_present=True,
    )
    answer_mode = _decide(
        _report(),
        review_policy="auto",
        render_mode="answer",
        suspected_data_present=True,
    )

    assert report_mode.task_status == "awaiting_review"
    assert report_mode.reason_code == "suspected_data_formal_report"
    assert answer_mode.publication == "published"


def test_off_policy_never_waits_for_review() -> None:
    decision = _decide(
        _causal_report(),
        review_policy="off",
        render_mode="report",
        suspected_data_present=True,
    )

    assert decision.publication == "published"


def test_partial_report_waits_for_review_under_strict_policy() -> None:
    # W0-2b (A5-02): a partial report no longer skips the review policy.
    decision = _decide(
        _report(
            limitations=[
                {
                    "code": "data_partial",
                    "message": "部分数据缺失。",
                    "next_step": "补数后重试。",
                }
            ],
        ),
        review_policy="strict",
        render_mode="report",
    )

    assert decision.task_status == "awaiting_review"
    assert decision.report_location == "report_draft"
    assert decision.reason_code == "review_policy_strict"


def test_failed_and_partial_paths_do_not_claim_completed_publication() -> None:
    failed = decide_completion(
        final_answer="失败。",
        terminal_outcome="failed",
        review_status=None,
        report=None,
        company_id=1,
    )
    partial = decide_completion(
        final_answer="资料不足。",
        terminal_outcome=None,
        review_status="partial",
        report=None,
        company_id=1,
    )

    assert failed.publication == "not_published"
    assert partial.task_status == "completed"  # 42-2a-2: a partial answer
    assert partial.publication == "not_published"


def test_failed_deterministic_validation_is_never_published_as_completed() -> None:
    decision = decide_completion(
        final_answer="销售额为 100。",
        terminal_outcome="completed",
        review_status="completed",
        report=_report(),
        company_id=1,
        deterministic_validation={
            "status": "failed",
            "checks": {"numbers_valid": False},
        },
    )

    assert decision.publication != "published"
    assert decision.task_status == "incomplete"


def test_a_round_stopped_for_retry_budget_is_never_fully_published() -> None:
    # Even with a validated, completed-looking report the answer stays partial.
    decision = decide_completion(
        final_answer="销售额为 100。",
        terminal_outcome="insufficient_evidence",
        terminal_reason="retry_budget_insufficient",
        review_status="completed",
        report=_report(),
        company_id=1,
        deterministic_validation={"status": "passed"},
    )

    assert decision.task_status == "completed"
    assert decision.publication == "published_partial"
    assert decision.reason_code == "retry_budget_insufficient"


@pytest.mark.parametrize(
    "reason",
    [
        "model_budget_exhausted",
        *MONTHLY_STOP_CODES.values(),
        "task_deadline_exceeded",
        "model_service_unavailable",
    ],
)
def test_a_stop_never_bypasses_the_gate_or_the_review_hold(reason) -> None:
    # W0-4: a result kept on a budget or time stop is checked like any other.
    held = decide_completion(
        final_answer="ok",
        terminal_outcome="completed",
        terminal_reason=reason,
        review_status="completed",
        report=_report(),
        company_id=1,
        review_policy="strict",
        render_mode="report",
    )
    assert held.task_status == "awaiting_review"
    rejected = decide_completion(
        final_answer="ok",
        terminal_outcome="completed",
        terminal_reason=reason,
        review_status="completed",
        report=_report(),
        company_id=1,
        deterministic_validation={"status": "failed"},
    )
    assert rejected.publication == "not_published"
    kept = decide_completion(
        final_answer="ok",
        terminal_outcome="completed",
        terminal_reason=reason,
        review_status="completed",
        report=_report(),
        company_id=1,
    )
    assert (kept.task_status, kept.publication) == ("completed", "published_partial")
