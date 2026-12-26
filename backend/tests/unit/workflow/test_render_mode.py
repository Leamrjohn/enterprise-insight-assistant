import pytest
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.lifecycle.render_mode import (
    EVIDENCE_VOLUME_THRESHOLD,
    resolve_render_mode,
    resolve_task_modes,
    stated_output_mode,
)


def _report(fact_count: int = 1, citation_count: int = 0) -> FinalAnalysisReport:
    return FinalAnalysisReport.model_validate(
        {
            "executive_summary": "已完成。",
            "confirmed_facts": [
                {
                    "fact_id": f"fact-{i}",
                    "statement": f"指标 {i} 为 100。",
                    "data_evidence_ids": ["data-1"],
                }
                for i in range(fact_count)
            ],
            "data_evidence": [
                {
                    "evidence_id": "data-1",
                    "purpose": "销售额",
                    "columns": ["销售额"],
                    "rows": [[100]],
                }
            ],
            "document_citations": [
                {"chunk_id": i + 1, "excerpt": "线索。"} for i in range(citation_count)
            ],
        }
    )


def _resolve(**overrides: object) -> tuple[str, str]:
    values: dict[str, object] = {
        "requested_output_mode": "auto",
        "default_output_mode": "auto",
        "analysis_depth": "point",
        "report": _report(),
        "suspected_data_present": False,
    }
    values.update(overrides)
    return resolve_render_mode(**values)  # type: ignore[arg-type]


def test_simple_question_defaults_to_a_short_answer() -> None:
    assert _resolve() == ("answer", "auto_default_answer")


@pytest.mark.parametrize("mode", ["answer", "report"])
def test_explicit_request_beats_preference_and_every_auto_rule(mode: str) -> None:
    other = "report" if mode == "answer" else "answer"
    assert _resolve(
        requested_output_mode=mode,
        default_output_mode=other,
        analysis_depth="diagnostic",
        suspected_data_present=True,
    ) == (mode, "explicit_request")


def test_user_preference_applies_when_this_turn_asked_nothing() -> None:
    assert _resolve(default_output_mode="report") == ("report", "user_preference")
    assert _resolve(default_output_mode="answer", analysis_depth="diagnostic") == (
        "answer",
        "user_preference",
    )


def test_without_a_report_auto_mode_can_only_answer() -> None:
    assert _resolve(report=None, analysis_depth="diagnostic") == (
        "answer",
        "auto_default_answer",
    )


def test_explicit_report_request_is_kept_even_without_a_report() -> None:
    # The flag records what was asked; the frontend shows the answer when no report exists.
    assert _resolve(requested_output_mode="report", report=None) == (
        "report",
        "explicit_request",
    )


def test_suspected_data_upgrades_before_diagnostic_and_volume() -> None:
    assert _resolve(
        suspected_data_present=True,
        analysis_depth="diagnostic",
        report=_report(fact_count=EVIDENCE_VOLUME_THRESHOLD),
    ) == ("report", "auto_anomaly")


def test_diagnostic_depth_upgrades_to_a_report() -> None:
    assert _resolve(analysis_depth="diagnostic") == ("report", "auto_diagnostic")


def test_evidence_volume_counts_facts_and_citations_together() -> None:
    below = _report(fact_count=EVIDENCE_VOLUME_THRESHOLD - 2, citation_count=1)
    at = _report(fact_count=EVIDENCE_VOLUME_THRESHOLD - 2, citation_count=2)
    assert _resolve(report=below) == ("answer", "auto_default_answer")
    assert _resolve(report=at) == ("report", "auto_evidence_volume")


@pytest.mark.parametrize("unknown", [None, "auto", "pdf"])
def test_unknown_mode_values_never_force_a_mode(unknown: object) -> None:
    assert _resolve(requested_output_mode=unknown, default_output_mode=unknown) == (
        "answer",
        "auto_default_answer",
    )


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("简单说下，不要报告", "answer"),
        ("华东区8月销售额多少？不用出报告了", "answer"),
        ("别给我写分析报告，直接说结论", "answer"),
        ("请出一份报告", "report"),
        ("分析华东区下滑原因，并生成一份详细的分析报告。", "report"),
        ("帮我写一份8月经营情况报告", "report"),
        ("华东区8月销售额多少？", None),
        ("报告里不要用太多颜色。", None),
        ("不要报告给别人", None),
        ("怎么生成一份报告？", None),
        ("供应商被要求写一份整改报告，期限多久？", None),
        ("质量部出了一份报告，结论是什么", None),
        ("上次那份应收风险分析报告的结论是什么", None),
        ("", None),
    ],
)
def test_stated_output_mode_reads_only_plain_requests(
    question: str, expected: str | None
) -> None:
    assert stated_output_mode(question) == expected


@pytest.mark.parametrize(
    ("question", "shown", "reviewed"),
    [
        # "不要报告" shortens the display but keeps the hold the data earned.
        ("不要报告", "answer", "report"),
        ("请出一份报告", "report", "report"),
        ("销售额多少", "report", "report"),
    ],
)
def test_stated_words_never_lift_a_review_hold(
    question: str, shown: str, reviewed: str
) -> None:
    mode, _, review_mode = resolve_task_modes(
        question,
        requested_output_mode="auto",
        default_output_mode="auto",
        analysis_depth="point",
        report=_report(),
        suspected_data_present=True,
    )
    assert (mode, review_mode) == (shown, reviewed)
