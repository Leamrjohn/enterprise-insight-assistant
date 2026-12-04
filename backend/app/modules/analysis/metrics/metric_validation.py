"""Deterministic metric, time, unit, and SQL-lineage validation."""

import re
from dataclasses import dataclass
from datetime import date

import sqlglot
from app.modules.analysis.catalog.semantic_catalog import BUSINESS_JOINS
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_catalog import (
    MetricDefinition,
    get_metric_definition,
)
from sqlglot import exp
from sqlglot.errors import ParseError, SqlglotError


@dataclass(frozen=True)
class MetricQueryAssessment:
    status: str
    reason: str
    definition: MetricDefinition | None
    lineage_columns: tuple[str, ...]


def assess_metric_query(
    sql: str,
    contract: QueryContract | None,
    *,
    evaluation_scope: dict[str, object] | None = None,
) -> MetricQueryAssessment:
    """Accept only a declared metric whose technical lineage is visible in SQL."""
    if contract is None or contract.metric_definition_ref is None:
        return MetricQueryAssessment(
            status="insufficient",
            reason="查询契约未声明指标定义引用。",
            definition=None,
            lineage_columns=(),
        )
    definition = get_metric_definition(contract.metric_definition_ref)
    if definition is None:
        return MetricQueryAssessment(
            status="irrelevant",
            reason="查询引用了未注册的指标定义。",
            definition=None,
            lineage_columns=(),
        )
    if contract.time_scope_column != definition.time_column:
        return MetricQueryAssessment(
            status="insufficient",
            reason="查询契约的时间列与指标定义不一致。",
            definition=definition,
            lineage_columns=(),
        )
    try:
        statements = sqlglot.parse(sql, read="postgres")
    except ParseError:
        return MetricQueryAssessment(
            status="irrelevant",
            reason="无法从候选 SQL 提取指标血缘。",
            definition=definition,
            lineage_columns=(),
        )
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return MetricQueryAssessment(
            status="irrelevant",
            reason="指标血缘只接受单条 SELECT。",
            definition=definition,
            lineage_columns=(),
        )
    statement = statements[0]
    aliases = {
        table.alias_or_name: table.name for table in statement.find_all(exp.Table)
    }
    lineage_columns = tuple(
        sorted(
            {
                _canonical_column(column, aliases)
                for column in statement.find_all(exp.Column)
                if column.table or len(aliases) == 1
            }
        )
    )
    aggregates = _required_aggregates(statement, aliases, definition)
    if not aggregates:
        return MetricQueryAssessment(
            status="insufficient",
            reason=f"候选 SQL 未按指标定义聚合：{definition.aggregate_display}",
            definition=definition,
            lineage_columns=lineage_columns,
        )
    aggregate_table = definition.aggregate_source_column.split(".", 1)[0]
    safe = [
        node
        for node in aggregates
        if _is_count_distinct(node) or not _fan_out_tables(node, aggregate_table)
    ]
    if not safe:
        tables = "、".join(_fan_out_tables(aggregates[0], aggregate_table))
        return MetricQueryAssessment(
            status="insufficient",
            reason=(
                f"候选 SQL 在聚合的同一层关联了 {tables}，{aggregate_table} 的一行会被"
                "重复计算；请改用 IN/EXISTS 子查询筛选，或先汇总再关联。"
            ),
            definition=definition,
            lineage_columns=lineage_columns,
        )
    scope = safe[0].find_ancestor(exp.Select) or statement
    for column, expected_value in definition.mandatory_equals:
        if not _has_required_equality(scope, aliases, column, expected_value):
            return MetricQueryAssessment(
                status="insufficient",
                reason=f"候选 SQL 缺少指标定义要求的筛选：{column} = {expected_value}",
                definition=definition,
                lineage_columns=lineage_columns,
            )
    missing_columns = sorted(definition.source_columns - set(lineage_columns))
    if missing_columns:
        return MetricQueryAssessment(
            status="insufficient",
            reason="候选 SQL 缺少指标定义要求的血缘列：" + "、".join(missing_columns),
            definition=definition,
            lineage_columns=lineage_columns,
        )
    scope_reason = _comparison_scope_reason(
        statement,
        aliases=aliases,
        contract=contract,
        evaluation_scope=evaluation_scope,
    )
    if scope_reason is not None:
        return MetricQueryAssessment(
            status="incomplete",
            reason=scope_reason,
            definition=definition,
            lineage_columns=lineage_columns,
        )
    return MetricQueryAssessment(
        status="supported",
        reason="指标定义、业务时间列和 SQL 技术血缘一致。",
        definition=definition,
        lineage_columns=lineage_columns,
    )


def _comparison_scope_reason(
    statement: exp.Select,
    *,
    aliases: dict[str, str],
    contract: QueryContract,
    evaluation_scope: dict[str, object] | None,
) -> str | None:
    """Require a frozen two-month scope to appear in the SQL time predicate."""
    if not isinstance(evaluation_scope, dict):
        return None
    period = evaluation_scope.get("period")
    if not isinstance(period, str):
        return None
    match = re.fullmatch(
        r"(20\d{2})-(0[1-9]|1[0-2])\s+compared_to\s+"
        r"(20\d{2})-(0[1-9]|1[0-2])",
        period,
    )
    if match is None:
        return None
    current = f"{match.group(1)}-{match.group(2)}"
    comparison = f"{match.group(3)}-{match.group(4)}"
    where = statement.args.get("where")
    if where is None or not any(
        _canonical_column(column, aliases) == contract.time_scope_column
        for column in where.find_all(exp.Column)
    ):
        return "候选 SQL 未在 WHERE 条件中使用冻结的业务时间列。"
    literal_months = {
        item.this[:7]
        for item in where.find_all(exp.Literal)
        if item.is_string
        and re.fullmatch(r"20\d{2}-(?:0[1-9]|1[0-2])(?:-\d{2})?", item.this)
    }
    expected_months = {current, comparison}
    if expected_months.issubset(literal_months):
        return None
    lower_month, upper_month = min(expected_months), max(expected_months)
    if {lower_month, _next_month(upper_month)}.issubset(literal_months):
        return None
    return f"候选 SQL 的时间谓词未覆盖冻结的比较月份：{comparison} 与 {current}。"


def _next_month(month: str) -> str:
    value = date.fromisoformat(f"{month}-01")
    return (
        f"{value.year + 1}-01"
        if value.month == 12
        else f"{value.year}-{value.month + 1:02d}"
    )


def equality_filters(sql: str) -> set[str] | None:
    """What a query pins columns to, as "table.column=value" (R4 M13).

    From `column = 'literal'` and `column IN ('a', 'b')`, either side of the
    equals sign, with table aliases resolved ("c.region_code" ->
    "customers.region_code").  Negated predicates (NOT IN, NOT (...)) say what
    the query is not about, so they are skipped; so are joins (column = column).
    None when the SQL cannot be parsed.
    """
    try:
        statement = sqlglot.parse_one(sql, read="postgres")
    except SqlglotError:
        return None
    aliases = {
        table.alias_or_name: table.name for table in statement.find_all(exp.Table)
    }
    pairs: set[str] = set()
    for predicate in statement.find_all(exp.EQ, exp.In):
        if predicate.find_ancestor(exp.Not) is not None:
            continue
        if isinstance(predicate, exp.EQ):
            sides = [
                (predicate.left, [predicate.right]),
                (predicate.right, [predicate.left]),
            ]
        else:
            sides = [(predicate.this, predicate.expressions)]
        for column, values in sides:
            if (
                isinstance(column, exp.Column)
                and values
                and all(isinstance(value, exp.Literal) for value in values)
            ):
                name = _canonical_column(column, aliases)
                pairs |= {f"{name}={value.this}" for value in values}
    return pairs


def _canonical_column(column: exp.Column, aliases: dict[str, str]) -> str:
    # With one table in the query an unqualified column can only belong to it.
    if not column.table and len(aliases) == 1:
        return f"{next(iter(aliases.values()))}.{column.name}"
    return f"{aliases.get(column.table, column.table)}.{column.name}"


def _canonical_expression(argument: exp.Expression, aliases: dict[str, str]) -> str:
    def qualify(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            table, name = _canonical_column(node, aliases).split(".", 1)
            return exp.column(name, table=table)
        return node

    return argument.unnest().copy().transform(qualify).sql(dialect="postgres")


def _has_required_equality(
    scope: exp.Select,
    aliases: dict[str, str],
    expected_column: str,
    expected_value: str,
) -> bool:
    """The filter must narrow every aggregated row: a top-level AND conjunct.

    It may sit in WHERE, or in the ON of a join that cannot keep unfiltered rows
    of that table (an inner join, or the joined table itself).  Inside OR, NOT or
    CASE the literal can appear without restricting anything.
    """
    conditions = []
    where = scope.args.get("where")
    if where is not None:
        conditions.append(where.this)
    filtered_table = expected_column.split(".", 1)[0]
    for join in scope.args.get("joins") or []:
        on = join.args.get("on")
        joined = join.this.name if isinstance(join.this, exp.Table) else None
        if on is not None and (not join.side or joined == filtered_table):
            conditions.append(on)
    conjuncts = [
        part.unnest()
        for condition in conditions
        for part in (
            condition.flatten() if isinstance(condition, exp.And) else [condition]
        )
    ]
    for conjunct in conjuncts:
        if isinstance(conjunct, exp.EQ):
            pairs = [(conjunct.left, conjunct.right), (conjunct.right, conjunct.left)]
        elif isinstance(conjunct, exp.In) and len(conjunct.expressions) == 1:
            pairs = [(conjunct.this, conjunct.expressions[0])]
        else:
            continue
        for column, value in pairs:
            if (
                isinstance(column, exp.Column)
                and isinstance(value, exp.Literal)
                and _canonical_column(column, aliases) == expected_column
                and value.this == expected_value
            ):
                return True
    return False


def _required_aggregates(
    statement: exp.Select,
    aliases: dict[str, str],
    definition: MetricDefinition,
) -> list[exp.Expression]:
    aggregate_type = exp.Sum if definition.aggregate_function == "SUM" else exp.Count
    found: list[exp.Expression] = []
    for aggregate in statement.find_all(aggregate_type):
        # A defaulted sum would report 0 where the honest answer is "no data".
        if aggregate.find_ancestor(exp.Coalesce) is not None:
            continue
        argument = aggregate.this
        if _is_count_distinct(aggregate):
            argument = argument.expressions[0]
        if definition.aggregate_expressions:
            if (
                _canonical_expression(argument, aliases)
                in definition.aggregate_expressions
            ):
                found.append(aggregate)
            continue
        if isinstance(argument, exp.Column) and (
            _canonical_column(argument, aliases) == definition.aggregate_source_column
        ):
            found.append(aggregate)
    return found


def _is_count_distinct(aggregate: exp.Expression) -> bool:
    """COUNT(DISTINCT key) counts each row once however many rows a join adds."""
    argument = aggregate.this
    return (
        isinstance(aggregate, exp.Count)
        and isinstance(argument, exp.Distinct)
        and len(argument.expressions) == 1
    )


def _many_to_one_parents() -> dict[str, set[str]]:
    # The foreign-key side of a join is the "many" side: an order has many items.
    parents: dict[str, set[str]] = {}
    for join in BUSINESS_JOINS:
        parents.setdefault(join.left_table, set()).add(join.right_table)
    return parents


def _fan_out_tables(aggregate: exp.Expression, aggregate_table: str) -> list[str]:
    """Tables joined next to the aggregate that can repeat an aggregate_table row.

    Only tables reached from aggregate_table by many-to-one steps keep one row per
    aggregate row.  Tables inside subqueries (IN/EXISTS filters) add no rows.
    shortcut: a table absent from BUSINESS_JOINS (regions, employees: lookups) is
    not judged, since its cardinality is unknown; add its joins to the catalog
    to cover it.
    """
    parents = _many_to_one_parents()
    known = set(parents) | {table for ups in parents.values() for table in ups}
    safe, frontier = {aggregate_table}, [aggregate_table]
    while frontier:
        for parent in parents.get(frontier.pop(), ()):
            if parent not in safe:
                safe.add(parent)
                frontier.append(parent)
    scope = aggregate.find_ancestor(exp.Select)
    if scope is None:
        return []
    from_ = scope.args.get("from_")
    sources = [from_.this] if from_ is not None else []
    sources += [join.this for join in scope.args.get("joins") or []]
    return sorted(
        {
            source.name
            for source in sources
            if isinstance(source, exp.Table)
            and source.name in known
            and source.name not in safe
        }
    )
