"""W2-3: code computes changes, extremes and shares, or states nothing at all."""

from datetime import date

import pytest
from app.modules.analysis.metrics import facts as facts_module
from app.modules.analysis.metrics.derived import derive_statements
from app.modules.reporting.composer import compose_report
from app.modules.reporting.reviewer_agent import (
    _format_data_result,
    _validate_final_answer,
)
from app.modules.workflow.lifecycle.render_mode import resolve_render_mode

TODAY = date(2025, 12, 23)
SALES = (
    "SELECT c.region_code AS region, SUM(o.total_amount) AS revenue"
    " FROM sales_orders o JOIN customers c ON c.id = o.customer_id"
    " WHERE o.status = 'delivered' GROUP BY c.region_code"
)
REGIONS = [["华东", "300.50"], ["华北", "100"], ["华南", "99.50"]]
MONTHLY = (
    "SELECT to_char(o.order_date, 'YYYY-MM') AS month, SUM(o.total_amount) AS revenue"
    " FROM sales_orders o WHERE o.status = 'delivered'"
    " AND o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-10-01'"
    " GROUP BY 1 ORDER BY 1"
)
MONTHS = [["2025-07", 200], ["2025-08", 250], ["2025-09", 150]]


def _derive(sql, rows, today=TODAY):
    return derive_statements(sql, ["a", "b"], ["区域", "销售额"], rows, today=today)


def test_a_category_gets_its_extremes_and_its_shares():
    assert _derive(SALES, REGIONS) == [
        "所列各项中，销售额最高的是华东（300.50），最低的是华南（99.50）。",
        "占所列各项销售额合计（500.00）的比例：华东 60.10%，华北 20.00%，华南 19.90%。",
    ]


def test_months_get_changes_that_name_both_ends():
    assert _derive(MONTHLY, MONTHS) == [
        "销售额：2025-09 比 2025-08 减少 100，降幅 40.00%。",
        "销售额：2025-09 比 2025-07 减少 50，降幅 25.00%。",
    ]
    assert _derive(MONTHLY, [["2025-07", 0], ["2025-08", 5]]) == [
        "销售额：2025-08 比 2025-07 增加 5。"
    ]


def test_date_trunc_months_are_read_as_months():
    sql = MONTHLY.replace(
        "to_char(o.order_date, 'YYYY-MM')", "date_trunc('month', o.order_date)::date"
    )
    rows = [["2025-07-01", 200], ["2025-08-01", 250]]
    assert _derive(sql, rows) == ["销售额：2025-08 比 2025-07 增加 50，增幅 25.00%。"]


@pytest.mark.parametrize(
    "sql",
    [
        SALES + " LIMIT 3",
        SALES.replace("sales_orders o", "sales_orders o TABLESAMPLE SYSTEM (10)"),
        SALES.replace("SUM(o.total_amount)", "ROUND(SUM(o.total_amount))"),
        SALES.replace("SUM(o.total_amount)", "ROUND(SUM(o.total_amount), -4)"),
        SALES.replace("SUM(o.total_amount)", "SUM(o.total_amount)::int"),
        SALES.replace("c.region_code", "upper(c.region_code)"),
        SALES + " FETCH FIRST 3 ROWS ONLY",
        SALES + " OFFSET 1",
        SALES + " HAVING SUM(o.total_amount) > 10",
        SALES.replace("SUM(", "SUM(DISTINCT "),
        SALES.replace("o.total_amount", "CASE WHEN o.id > 9 THEN o.total_amount END"),
        SALES.replace("SUM(o.total_amount)", "SUM(o.total_amount) / COUNT(o.id)"),
        SALES.replace("SUM(o.total_amount)", "SUM(SUM(o.total_amount)) OVER ()"),
        SALES.replace("GROUP BY c.region_code", "GROUP BY ROLLUP (c.region_code)"),
        SALES.replace("GROUP BY c.region_code", "GROUP BY c.id"),
        SALES.replace("GROUP BY c.region_code", "GROUP BY c.region_code, c.id"),
        SALES.replace("sales_orders o", "(SELECT * FROM sales_orders LIMIT 9) o"),
        "WITH t AS (SELECT 1) " + SALES,
        SALES + " UNION ALL " + SALES,
        SALES.replace(" GROUP BY c.region_code", ""),
        "not sql at all (",
        None,
    ],
)
def test_a_query_that_may_show_part_of_the_groups_derives_nothing(sql):
    assert _derive(sql, REGIONS) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("DATE '2025-10-01'", "DATE '2025-09-15'"),
        ("DATE '2025-07-01'", "DATE '2025-07-02'"),
        ("< DATE '2025-10-01'", "<= DATE '2025-10-01'"),
        ("DATE '2025-10-01'", "CURRENT_DATE"),
        ("DATE '2025-10-01'", "'20250915'"),
        ("DATE '2025-10-01'", "'2025/09/15'"),
        ("DATE '2025-10-01'", "o.due_date"),
        ("o.status = 'delivered'", "o.order_date = '2025-08-03'"),
        ("o.status = 'delivered'", "o.order_date IN ('3 Aug 2025', '2 Sep 2025')"),
        # Filtered by one date, shown by another: the last month is only a tail.
        ("to_char(o.order_date", "to_char(o.delivered_date"),
        # ISO weeks look like months.
        ("'YYYY-MM'", "'IYYY-IW'"),
        ("DATE '2025-10-01'", "DATE '2025-07-01' + INTERVAL '3 months'"),
        ("o.order_date >= DATE '2025-07-01' AND ", ""),
        ("o.status = 'delivered'", "NOT o.status = 'x'"),
    ],
)
def test_a_period_that_may_cut_a_month_derives_nothing(old, new):
    assert old in MONTHLY
    assert _derive(MONTHLY.replace(old, new), MONTHS) == []


def test_a_month_cut_inside_a_parenthesized_join_derives_nothing():
    sql = MONTHLY.replace(
        "FROM sales_orders o",
        "FROM (sales_orders o JOIN customers c ON c.id = o.customer_id"
        " AND o.order_date <= DATE '2025-09-15')",
    )
    assert _derive(sql, MONTHS) == []


def test_rows_finer_than_what_is_shown_derive_nothing():
    # PostgreSQL groups by the input column of that name, so by day.
    sql = MONTHLY.replace("AS month", "AS order_date").replace(
        "GROUP BY 1", "GROUP BY order_date"
    )
    assert _derive(sql, [["2025-07", 100], ["2025-07", 900], ["2025-08", 50]]) == []


def test_month_numbers_are_not_a_category():
    sql = SALES.replace("c.region_code", "EXTRACT(MONTH FROM o.order_date)")
    assert _derive(sql, [["11", 900], ["12", 300]]) == []
    assert _derive(SALES, [["11", 900], ["12", 300]]) == []


@pytest.mark.parametrize(
    "shown",
    [
        "ROUND(SUM(o.total_amount)::numeric, 2)",
        "COALESCE(SUM(o.total_amount), 0)",
    ],
)
def test_harmless_wrappers_still_count(shown):
    assert len(_derive(SALES.replace("SUM(o.total_amount)", shown), REGIONS)) == 2


def test_a_month_that_is_not_over_derives_nothing():
    assert _derive(MONTHLY, MONTHS, today=date(2025, 9, 30)) == []
    assert _derive(MONTHLY, MONTHS, today=date(2025, 10, 1)) != []


def test_between_and_month_ends_are_whole_months():
    sql = MONTHLY.replace(
        "o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-10-01'",
        "o.order_date BETWEEN '2025-07-01' AND '2025-09-30'",
    )
    assert len(_derive(sql, MONTHS)) == 2


def test_averages_ties_negatives_nulls_and_days():
    average = SALES.replace("SUM(", "AVG(")
    assert len(_derive(average, REGIONS)) == 1  # extremes, no share
    assert _derive(average, [["华东", 1], ["华北", 1]]) == []
    assert len(_derive(SALES, [["华东", -1], ["华北", 5]])) == 1
    assert _derive(SALES, [["华东", None], ["华北", 5]]) == []
    assert _derive(SALES, [[None, 1], ["华北", 5]]) == []
    assert _derive(SALES, [["2025-07-03", 1], ["2025-07-04", 5]]) == []
    assert _derive(SALES, [["华东", 1]]) == []


def _data(rows, **extra):
    return {
        "status": "ready",
        "evidence": [
            {"sql": SALES, "columns": ["区域", "销售额"], "rows": rows, **extra}
        ],
    }


def _check(answer, data, content="无关内容。"):
    return _validate_final_answer(
        answer=answer,
        question="各区域销售额？",
        asked="",
        user_id=7,
        data_result=data,
        knowledge_evidences=[{"chunk_id": 1, "content": content}],
        citation_validator=None,
    )[1]["numbers_valid"]


def test_derived_facts_are_published_in_the_report_and_the_answer():
    data = _data(REGIONS)
    report = compose_report(data_result=data, knowledge_result={}, route="data_only")
    assert [fact.fact_id for fact in report.confirmed_facts] == [
        *("fact-1", "fact-2", "fact-3"),
        *("derived-1", "derived-2"),
    ]
    answer = _format_data_result(data)
    assert all(fact.statement in answer for fact in report.confirmed_facts[3:])
    assert _check(answer, data)


def test_a_derived_share_does_not_vouch_for_a_number_the_model_made_up():
    data = _data([["华东", 58], ["华北", 942]])  # 5.80% and 94.20%
    answer = _format_data_result(data)
    assert "5.80%" in answer
    assert _check(answer, data)
    assert not _check(f"{answer}\n折扣下调约 6%。", data)
    assert not _check(f"{answer}\n占比 5.8%。", data)


def test_a_result_not_shown_whole_derives_nothing():
    many = [[f"区{chr(0x4E00 + i)}", i + 1] for i in range(25)]
    for data in (_data(many), _data(REGIONS, truncated=True)):
        assert "计算得出" not in _format_data_result(data)


def test_derived_facts_do_not_turn_a_short_answer_into_a_report(monkeypatch):
    monkeypatch.setattr(facts_module, "business_today", lambda: TODAY)
    report = compose_report(
        data_result=_data(REGIONS), knowledge_result={}, route="data_only"
    )
    assert len(report.confirmed_facts) == 5
    assert (
        resolve_render_mode(
            requested_output_mode=None,
            default_output_mode=None,
            analysis_depth="point",
            report=report,
            suspected_data_present=False,
        )[0]
        == "answer"
    )
