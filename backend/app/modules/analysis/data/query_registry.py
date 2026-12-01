from dataclasses import dataclass
from datetime import date
from typing import Any

from app.modules.analysis.data.data_request import DataRequest


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    parameters: dict[str, Any]
    allowed_tables: frozenset[str]


SINGLE_REGION_REVENUE_COMPARISON_SQL = """
SELECT
    to_char(o.order_date, 'YYYY-MM') AS "月份",
    SUM(o.total_amount) AS "销售额"
FROM sales_orders AS o
JOIN customers AS c ON c.id = o.customer_id
WHERE o.status = 'delivered'
  AND (
      (
          o.order_date >= %(current_month)s
          AND o.order_date < %(current_month)s + INTERVAL '1 month'
      )
      OR (
          o.order_date >= %(comparison_month)s
          AND o.order_date < %(comparison_month)s + INTERVAL '1 month'
      )
  )
  AND (%(region)s::text IS NULL OR c.region_code = %(region)s::text)
GROUP BY to_char(o.order_date, 'YYYY-MM')
ORDER BY "月份" DESC
LIMIT %(limit)s
"""

ALL_REGIONS_REVENUE_COMPARISON_SQL = """
SELECT
    c.region_code AS "区域",
    to_char(o.order_date, 'YYYY-MM') AS "月份",
    SUM(o.total_amount) AS "销售额"
FROM sales_orders AS o
JOIN customers AS c ON c.id = o.customer_id
WHERE o.status = 'delivered'
  AND (
      (
          o.order_date >= %(current_month)s
          AND o.order_date < %(current_month)s + INTERVAL '1 month'
      )
      OR (
          o.order_date >= %(comparison_month)s
          AND o.order_date < %(comparison_month)s + INTERVAL '1 month'
      )
  )
  AND (%(region)s::text IS NULL OR c.region_code = %(region)s::text)
GROUP BY c.region_code, to_char(o.order_date, 'YYYY-MM')
ORDER BY c.region_code ASC, "月份" DESC
LIMIT %(limit)s
"""


def _next_month_start(month_start: date) -> date:
    if month_start.month == 12:
        return date(month_start.year + 1, 1, 1)
    return date(month_start.year, month_start.month + 1, 1)


def compile_business_query(request: DataRequest) -> CompiledQuery:
    if request.query_id != "regional_revenue_comparison":
        raise ValueError(f"Query is not implemented: {request.query_id}")

    sql = (
        ALL_REGIONS_REVENUE_COMPARISON_SQL
        if request.region is None
        else SINGLE_REGION_REVENUE_COMPARISON_SQL
    )
    return CompiledQuery(
        sql=sql,
        parameters={
            "current_month": request.current_month,
            "comparison_month": request.comparison_month,
            "region": request.region,
            "limit": request.limit,
        },
        allowed_tables=frozenset({"customers", "sales_orders"}),
    )


def render_compiled_sql(request: DataRequest) -> str:
    """Render validated enum/date fields into SQL text for lineage and evidence audit.

    Database execution always uses compile_business_query() with bound parameters;
    this text is never sent to a database cursor.
    """
    if request.query_id != "regional_revenue_comparison":
        raise ValueError(f"Query is not implemented: {request.query_id}")
    cur_start = request.current_month.isoformat()
    cur_end = _next_month_start(request.current_month).isoformat()
    cmp_start = request.comparison_month.isoformat()
    cmp_end = _next_month_start(request.comparison_month).isoformat()
    select_cols = (
        'c.region_code AS "区域", to_char(o.order_date, \'YYYY-MM\') AS "月份"'
        if request.region is None
        else "to_char(o.order_date, 'YYYY-MM') AS \"月份\""
    )
    group_cols = (
        "c.region_code, to_char(o.order_date, 'YYYY-MM')"
        if request.region is None
        else "to_char(o.order_date, 'YYYY-MM')"
    )
    region_clause = (
        "" if request.region is None else f" AND c.region_code = '{request.region}'"
    )
    return (
        f'SELECT {select_cols}, SUM(o.total_amount) AS "销售额" '
        "FROM sales_orders AS o "
        "JOIN customers AS c ON c.id = o.customer_id "
        "WHERE o.status = 'delivered' "
        f"AND ((o.order_date >= '{cur_start}' AND o.order_date < '{cur_end}') "
        f"OR (o.order_date >= '{cmp_start}' AND o.order_date < '{cmp_end}'))"
        f"{region_clause} "
        f"GROUP BY {group_cols} "
        f"LIMIT {request.limit}"
    )
