"""R4 M3 and M5: importance, business validity and the subject are decided by code."""

from datetime import date

import pytest
from app.modules.analysis.data.data_request import region_code
from app.modules.memory.service import (
    MemorySubject,
    business_valid_until,
    memory_importance,
    memory_relevance,
    memory_subject,
    structured_subject_key,
)
from app.modules.reporting.schemas import (
    DataEvidence,
    DocumentCitation,
    DocumentFinding,
    DocumentQualification,
    FinalAnalysisReport,
    Limitation,
    MetricAssessment,
)

TODAY = date(2026, 12, 2)


def _report(status, *, data=False, documents=False, qualified=False):
    finding = DocumentFinding.model_construct(
        qualifications=[DocumentQualification.model_construct()] if qualified else []
    )
    return FinalAnalysisReport.model_construct(
        limitations=[]
        if status == "completed"
        else [Limitation.model_construct(code="data_empty")],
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


# --- R4 M5 and M13: the subject is metric + entities + period, not the question
# text; the entities are what the executed SQL filtered on, not the Planner's words


def _sql(where: str) -> str:
    return (
        "SELECT SUM(o.total_amount) FROM sales_orders AS o "
        f"JOIN customers AS c ON c.id = o.customer_id WHERE {where}"
    )


EAST_SQL = _sql("c.region_code = 'EAST' AND o.status = 'delivered'")
EAST = ("customers.region_code=EAST", "sales_orders.status=delivered")


def _metric_report(*refs, sqls=None):
    sqls = sqls or [EAST_SQL] * len(refs)
    return FinalAnalysisReport.model_construct(
        data_evidence=[
            DataEvidence.model_construct(
                sql=sql,
                metric_assessment=(
                    MetricAssessment.model_construct(metric_definition_ref=ref)
                    if ref != "no-assessment"
                    else None
                ),
            )
            for ref, sql in zip(refs, sqls)
        ],
        document_citations=[],
        document_findings=[],
    )


def test_any_wording_that_queries_the_same_region_is_one_subject() -> None:
    report = _metric_report("revenue/v1")
    first = memory_subject(
        "2025年8月华东大区销售额", {"entities": ["华东大区"]}, report, TODAY
    )
    second = memory_subject(
        "华东区2025年8月的销售额", {"entities": ["华东区"]}, report, TODAY
    )

    assert first == second
    assert first == MemorySubject(
        metric="revenue/v1",
        entities=EAST,
        period_start=date(2025, 8, 1),
        period_end=date(2025, 8, 31),
        period_text=None,
    )
    assert structured_subject_key(1, first) == structured_subject_key(1, second)


def test_metrics_from_one_query_or_two_are_one_subject() -> None:
    together = _metric_report("avg_order_amount/v1,revenue/v1")
    apart = _metric_report("revenue/v1", "avg_order_amount/v1")
    overlapping = _metric_report("avg_order_amount/v1,revenue/v1", "revenue/v1")

    subjects = [
        memory_subject("2025年8月华东销售额", {}, report, TODAY)
        for report in (together, apart, overlapping)
    ]

    assert subjects[0] is not None
    assert subjects[0].metric == "avg_order_amount/v1,revenue/v1"
    assert subjects[0] == subjects[1] == subjects[2]


def test_another_region_or_company_is_another_subject() -> None:
    east = memory_subject(
        "2025年8月华东销售额", {}, _metric_report("revenue/v1"), TODAY
    )
    north = memory_subject(
        "2025年8月华北销售额",
        {},
        _metric_report("revenue/v1", sqls=[_sql("c.region_code = 'NORTH'")]),
        TODAY,
    )

    assert east is not None and north is not None
    assert structured_subject_key(1, east) != structured_subject_key(1, north)
    assert structured_subject_key(1, east) != structured_subject_key(2, east)


def test_a_customer_named_like_a_region_is_not_the_region() -> None:
    region = memory_subject(
        "2025年8月华东销售额", {}, _metric_report("revenue/v1"), TODAY
    )
    customer = memory_subject(
        "2025年8月华东贸易销售额",
        {},
        _metric_report("revenue/v1", sqls=[_sql("c.name = '华东贸易'")]),
        TODAY,
    )

    assert region is not None and customer is not None
    assert customer.entities == ("customers.name=华东贸易",)
    assert structured_subject_key(1, region) != structured_subject_key(1, customer)


def test_entities_and_metrics_are_sorted_and_deduplicated() -> None:
    report = _metric_report(
        "revenue/v1",
        "order_count/v1",
        "revenue/v1",
        sqls=[
            _sql("c.region_code = 'NORTH'"),
            _sql("c.region_code IN ('EAST', 'NORTH')"),
            _sql("c.region_code = 'NORTH'"),
        ],
    )
    subject = memory_subject("2025年8月销售额", {}, report, TODAY)

    assert subject is not None
    assert subject.metric == "order_count/v1,revenue/v1"
    assert subject.entities == (
        "customers.region_code=EAST",
        "customers.region_code=NORTH",
    )


def test_what_the_query_excludes_is_not_an_entity() -> None:
    subject = memory_subject(
        "2025年8月除西部外销售额",
        {},
        _metric_report(
            "revenue/v1", sqls=[_sql("c.region_code NOT IN ('WEST') AND c.id = o.id")]
        ),
        TODAY,
    )

    assert subject is not None and subject.entities == ()


@pytest.mark.parametrize("sql", [None, "SELECT FROM WHERE ((("])
def test_without_readable_sql_the_subject_falls_back(sql) -> None:
    assert (
        memory_subject(
            "2025年8月华东销售额", {}, _metric_report("revenue/v1", sqls=[sql]), TODAY
        )
        is None
    )


def test_a_comparison_spans_both_periods() -> None:
    subject = memory_subject(
        "2026年12月和2025年12月对比", {}, _metric_report("revenue/v1"), TODAY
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
        {"period": planner_period},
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
        "本季度华东销售额", {"period": "2026-Q4"}, _metric_report("revenue/v1"), TODAY
    )

    assert subject is not None
    assert (subject.period_start, subject.period_end) == (None, None)
    assert subject.period_text == "2026-Q4"


@pytest.mark.parametrize(
    "report", [_metric_report(), _metric_report(None), _metric_report("no-assessment")]
)
def test_no_registered_metric_falls_back_to_the_question_hash(report) -> None:
    assert memory_subject("华东大客户有哪些风险", {}, report, TODAY) is None


# --- R4 M13: region names, and recall across them


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("华东", "EAST"),
        ("华东区", "EAST"),
        ("华东大区", "EAST"),
        ("西部", "WEST"),  # the official name (regions table)
        ("西部区域", "WEST"),
        ("华西区", "WEST"),  # colloquial, kept for the evaluation set
        ("east", "EAST"),
        ("华东贸易", None),
        ("销售额", None),
    ],
)
def test_region_names_resolve_to_one_code(name, code) -> None:
    assert region_code(name) == code


def test_another_name_of_the_region_counts_as_found() -> None:
    # Before M13 no word matched, so this memory was never a candidate.
    assert memory_relevance("华西区坏账", "西部应收余额上升。") == pytest.approx(0.5)
    assert memory_relevance("华西区坏账", "华东应收余额上升。") == 0.0
