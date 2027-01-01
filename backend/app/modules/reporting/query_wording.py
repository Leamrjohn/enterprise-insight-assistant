"""The template answer's rows with unit and grouping, and what the query asked for.

Everything here is read from the SQL that ran and from the metric catalog, never
from the question.  What cannot be read for certain is left out.
"""

import re
from decimal import Decimal, InvalidOperation

import sqlglot
from app.modules.analysis.catalog.semantic_catalog import (
    BUSINESS_JOINS,
    FILTER_VALUE_DEFINITIONS,
    JoinDefinition,
)
from app.modules.analysis.metrics.derived import _bare_aggregate
from app.modules.analysis.metrics.facts import (
    StatedRows,
    fact_labels,
    render_data_fields,
)
from app.modules.analysis.metrics.metric_catalog import (
    MetricDefinition,
    get_metric_definition,
)
from app.modules.analysis.metrics.metric_validation import (
    _AGGREGATE_NODES,
    _canonical_column,
    _matches_metric_argument,
    _only_time_column,
    _select_table_aliases,
)
from app.modules.analysis.metrics.unregistered import _conjuncts
from app.modules.reporting.asked_period import queried_period
from app.modules.reporting.schemas import DataEvidence
from sqlglot import exp
from sqlglot.errors import SqlglotError

_REGIONS = FILTER_VALUE_DEFINITIONS["customers.region_code"]


def answer_wording(item: StatedRows) -> tuple[list[str], str]:
    """(the stated rows as the answer writes them, the lines on conditions)."""
    evidence = item.evidence
    select = _select(evidence.sql)
    if select is None:
        return item.rows, ""
    aliases = _select_table_aliases(select)
    metrics = _column_metrics(evidence, select, aliases)
    whole = [row for row in evidence.rows if len(row) == len(evidence.columns)]
    labels = fact_labels(evidence)
    rows = [
        render_data_fields(
            labels, [_shown(value, metrics.get(i)) for i, value in enumerate(row)]
        )
        for row in whole[: len(item.rows)]
    ]
    return rows, _conditions(evidence, select, aliases, list(metrics.values()))


def _select(sql: str | None) -> exp.Select | None:
    try:
        query = sqlglot.parse_one(sql or "", read="postgres")
    except SqlglotError:
        return None
    return query if isinstance(query, exp.Select) else None


def _column_metrics(
    evidence: DataEvidence, select: exp.Select, aliases: dict[str, str]
) -> dict[int, MetricDefinition]:
    """The columns that show a declared metric's own aggregate, unchanged."""
    assessment = evidence.metric_assessment
    if (
        assessment is None
        or assessment.status != "supported"
        or len(select.expressions) != len(evidence.columns)
        or select.find(exp.Star) is not None
    ):
        return {}
    declared = [
        definition
        for part in re.split("[,，、]", assessment.metric_definition_ref or "")
        if (definition := get_metric_definition(part.strip())) is not None
    ]
    found: dict[int, MetricDefinition] = {}
    for index, projection in enumerate(select.expressions):
        node = _bare_aggregate(projection)
        for metric in declared if node is not None else ():
            if isinstance(
                node, _AGGREGATE_NODES[metric.aggregate_function]
            ) and _matches_metric_argument(node.this, aliases, metric):
                found[index] = metric
    return found


def _shown(value: object, metric: MetricDefinition | None) -> object:
    """Grouped digits and the unit; through Decimal, so no digit changes."""
    if metric is None or value is None or isinstance(value, bool):
        return value
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return value
    if not number.is_finite():
        return value
    return f"{number:,f}" + ("元" if metric.unit == "CNY" else "")


def _conditions(
    evidence: DataEvidence,
    select: exp.Select,
    aliases: dict[str, str],
    metrics: list[MetricDefinition],
) -> str:
    assessment = evidence.metric_assessment
    time_column = assessment.time_column if assessment else None
    # Outer joins, subqueries and the like may not narrow what a condition names.
    plain = len(list(select.find_all(exp.Select))) == 1 and not any(
        join.side or join.method or join.args.get("using")
        for join in select.find_all(exp.Join)
    )
    parts: list[str] = []
    period = queried_period(evidence.sql, time_column) if plain else None
    if period:
        first, last = (f"{day.year}年{day.month}月{day.day}日" for day in period)
        parts.append(f"时间 {first}至{last}")
    regions: list[str] = []
    delivered = False
    # A column may filter for itself (FILTER, CASE, a comparison inside a SUM).
    other = any(
        column.find(exp.Filter, exp.Case, exp.If, exp.Predicate)
        for column in select.expressions
    ) or any(select.args.get(key) for key in ("having", "limit", "offset"))
    if not plain:
        other = other or select.find(exp.Where, exp.Having) is not None
    for clause in (
        select.args.get("where"),
        *(join.args.get("on") for join in select.find_all(exp.Join)),
    ):
        for part in _conjuncts(clause) if plain else ():
            part = part.unnest()
            if _is_join_key(part, aliases) or (
                period and time_column and _only_time_column(part, aliases, time_column)
            ):
                continue
            column, value = _equality(part, aliases)
            if column == "customers.region_code" and value in _REGIONS:
                regions.append(_REGIONS[value])
            elif column == "sales_orders.status" and value == "delivered":
                delivered = True
            else:
                other = True
    # Two different regions ANDed match nothing; listing both would read as their sum.
    if len(set(regions)) > 1:
        regions, other = [], True
    if regions:
        parts.append(f"地区 {regions[0]}")
    if delivered:
        parts.append("订单状态 已交付")
    if other:
        parts.append(f"{'另' if parts else ''}有其他筛选条件，见数据证据")
    notes = [metric.synonym_note for metric in metrics if metric.synonym_note]
    if any(metric.time_column == "sales_orders.order_date" for metric in metrics) and (
        any(column.name == "order_date" for column in select.find_all(exp.Column))
    ):
        notes.append("月份按下单日期算")
    lines = []
    if parts:
        lines.append(f"查询条件：{'；'.join(parts)}。")
    if notes:
        lines.append(f"口径说明：{'；'.join(dict.fromkeys(notes))}。")
    return "\n".join(lines)


def _is_join_key(part: exp.Expression, aliases: dict[str, str]) -> bool:
    """A registered join; any other column = column drops rows and is a filter."""
    if not (
        isinstance(part, exp.EQ)
        and isinstance(part.this, exp.Column)
        and isinstance(part.expression, exp.Column)
    ):
        return False
    left, right = (
        _canonical_column(side, aliases).rpartition(".")[::2]
        for side in (part.this, part.expression)
    )
    return (
        JoinDefinition(*left, *right) in BUSINESS_JOINS
        or JoinDefinition(*right, *left) in BUSINESS_JOINS
    )


def _equality(
    part: exp.Expression, aliases: dict[str, str]
) -> tuple[str | None, str | None]:
    if isinstance(part, exp.EQ):
        column, value = part.this, part.expression
    elif isinstance(part, exp.In) and len(part.expressions) == 1:
        column, value = part.this, part.expressions[0]
    else:
        return None, None
    if not isinstance(column, exp.Column) or not isinstance(value, exp.Literal):
        return None, None
    return _canonical_column(column, aliases), value.this
