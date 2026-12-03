"""R4 M3 and M5: importance, business validity and the subject are decided by code."""

from datetime import date

import pytest
from app.modules.memory.service import (
    MemorySubject,
    business_valid_until,
    memory_importance,
    memory_subject,
    structured_subject_key,
)
from app.modules.reporting.schemas import (
    DataEvidence,
    DocumentCitation,
    DocumentFinding,
    DocumentQualification,
    FinalAnalysisReport,
    MetricAssessment,
)

TODAY = date(2026, 12, 2)


def _report(status, *, data=False, documents=False, qualified=False):
    finding = DocumentFinding.model_construct(
        qualifications=[DocumentQualification.model_construct()] if qualified else []
    )
    return FinalAnalysisReport.model_construct(
        status=status,
        data_evidence=[DataEvidence.model_construct()] if data else [],
        document_citations=[DocumentCitation.model_construct()] if documents else [],
        document_findings=[finding],
    )


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (_report("completed"), 0.7),
        (_report("partial"), 0.3),
        (_report("completed", data=True), 0.7),  # one kind of evidence adds nothing
        (_report("completed", data=True, documents=True), 0.8),
        (_report("completed", qualified=True), 0.8),
        (_report("completed", data=True, documents=True, qualified=True), 0.9),
        (_report("partial", data=True, documents=True, qualified=True), 0.5),
    ],
)
def test_importance_follows_the_written_rules(report, expected) -> None:
    assert memory_importance(report) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        # A finished month stays true; events and the TTL retire it, not the date.
        ("2025年8月华东销售额", None),
        ("华东大客户有哪些风险", None),
        # Still running: today's figure is wrong tomorrow.
        ("2026年第四季度销售额", TODAY),
        ("今年销售额", TODAY),
        # Relative words carry no dates and mean something else tomorrow.
        ("本月华东销售额", TODAY),
        ("上个月销售额", TODAY),
        # One running period is enough.
        ("2026年12月和2025年12月对比", TODAY),
    ],
)
def test_only_running_or_relative_periods_get_a_validity_date(
    question, expected
) -> None:
    assert business_valid_until(question, TODAY) == expected


# --- R4 M5: the subject is metric + entities + period, not the question text


def _metric_report(*refs):
    return FinalAnalysisReport.model_construct(
        status="completed",
        data_evidence=[
            DataEvidence.model_construct(
                metric_assessment=(
                    MetricAssessment.model_construct(metric_definition_ref=ref)
                    if ref != "no-assessment"
                    else None
                )
            )
            for ref in refs
        ],
        document_citations=[],
        document_findings=[],
    )


def test_two_wordings_of_one_question_are_one_subject() -> None:
    report = _metric_report("revenue/v1")
    first = memory_subject("2025年8月华东销售额", {"entities": ["华东"]}, report, TODAY)
    second = memory_subject(
        "华东2025年8月的销售额", {"entities": [" 华东 "]}, report, TODAY
    )

    assert first == second
    assert first == MemorySubject(
        metric="revenue/v1",
        entities=("EAST",),
        period_start=date(2025, 8, 1),
        period_end=date(2025, 8, 31),
        period_text=None,
    )
    assert structured_subject_key(1, first) == structured_subject_key(1, second)


def test_another_region_or_company_is_another_subject() -> None:
    report = _metric_report("revenue/v1")
    east = memory_subject("2025年8月华东销售额", {"entities": ["华东"]}, report, TODAY)
    north = memory_subject("2025年8月华北销售额", {"entities": ["华北"]}, report, TODAY)

    assert east is not None and north is not None
    assert structured_subject_key(1, east) != structured_subject_key(1, north)
    assert structured_subject_key(1, east) != structured_subject_key(2, east)


def test_entities_and_metrics_are_sorted_and_deduplicated() -> None:
    report = _metric_report("revenue/v1", "order_count/v1", "revenue/v1", None)
    subject = memory_subject(
        "2025年8月销售额", {"entities": ["华北", "华东", "", "华北"]}, report, TODAY
    )

    assert subject is not None
    assert subject.metric == "order_count/v1,revenue/v1"
    assert subject.entities == ("EAST", "NORTH")


def test_a_comparison_spans_both_periods() -> None:
    subject = memory_subject(
        "2026年12月和2025年12月对比",
        {"entities": []},
        _metric_report("revenue/v1"),
        TODAY,
    )

    assert subject is not None
    assert (subject.period_start, subject.period_end) == (
        date(2025, 12, 1),
        date(2026, 12, 31),
    )


@pytest.mark.parametrize("planner_period", ["2026-12", "2026年12月"])
def test_without_dates_in_the_question_the_planner_period_is_parsed(
    planner_period,
) -> None:
    subject = memory_subject(
        "本月华东销售额",
        {"entities": ["华东"], "period": planner_period},
        _metric_report("revenue/v1"),
        TODAY,
    )

    assert subject is not None
    assert (subject.period_start, subject.period_end, subject.period_text) == (
        date(2026, 12, 1),
        date(2026, 12, 31),
        None,
    )


def test_an_unparsable_planner_period_is_kept_as_written() -> None:
    subject = memory_subject(
        "本季度华东销售额",
        {"entities": ["华东"], "period": "2026-Q4"},
        _metric_report("revenue/v1"),
        TODAY,
    )

    assert subject is not None
    assert (subject.period_start, subject.period_end) == (None, None)
    assert subject.period_text == "2026-Q4"


@pytest.mark.parametrize(
    "report", [_metric_report(), _metric_report(None), _metric_report("no-assessment")]
)
def test_no_registered_metric_falls_back_to_the_question_hash(report) -> None:
    assert (
        memory_subject("华东大客户有哪些风险", {"entities": None}, report, TODAY)
        is None
    )


def test_region_aliases_are_one_entity_and_other_names_are_kept() -> None:
    report = _metric_report("revenue/v1")
    keys = {
        structured_subject_key(
            1, memory_subject(question, {"entities": entities}, report, TODAY)
        )
        for question, entities in [
            ("2025年8月华东销售额", ["华东"]),
            ("2025年8月华东区销售额", ["华东区"]),
            ("华东 2025年8月 销售额怎么样", ["EAST"]),
        ]
    }
    customer = memory_subject(
        "2025年8月CUST-0280销售额", {"entities": ["CUST-0280"]}, report, TODAY
    )

    assert len(keys) == 1
    assert customer is not None and customer.entities == ("CUST-0280",)
