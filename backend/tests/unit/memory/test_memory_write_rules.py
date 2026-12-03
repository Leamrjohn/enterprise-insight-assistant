"""R4 M3: importance and business validity are decided by code at write time."""

from datetime import date

import pytest
from app.modules.memory.service import business_valid_until, memory_importance
from app.modules.reporting.schemas import (
    DataEvidence,
    DocumentCitation,
    DocumentFinding,
    DocumentQualification,
    FinalAnalysisReport,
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
