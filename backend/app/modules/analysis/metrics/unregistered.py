"""W2-0: queries that declare no registered metric: details, dimensions, other figures.

They run and are stated as facts marked "口径未登记", so everything here lists what is
accepted: an output, a time limit or a join that is not recognised is refused before the
query runs.  Tables, columns and permissions are checked by the SQL tool as always; the
text it runs is the original one, not the qualified copy read here.
"""

import re

import sqlglot
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.facts import REGISTERED_COLUMN_NAMES
from app.modules.analysis.metrics.metric_catalog import (
    METRIC_DEFINITIONS,
    MetricDefinition,
)
from app.modules.analysis.metrics.metric_validation import (
    INTEGER_DIVISION_REASON,
    MetricQueryAssessment,
    _comparison_scope_reason,
    _fan_out_tables,
    _has_required_equality,
    _is_bounded_time_predicate,
    _is_count_distinct,
    _scope_time_conditions,
    is_denominator,
    is_number,
    is_plain_window,
    loses_decimals,
    misnamed_unit_reason,
    scales_a_ratio,
)
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope

UNREGISTERED_REASON = (
    "查询没有对应的登记指标：统计口径由模型按问题推断，未经确认，其余检查已通过。"
)
_MAX_SQL_LENGTH = 10_000  # as the SQL validator, which runs later

# The time column registered metrics use for a table's rows.
_TIME_COLUMNS = {
    metric.aggregate_source_column.split(".", 1)[0]: metric.time_column
    for metric in METRIC_DEFINITIONS.values()
}
# to_char formats that only show a date.
_DATE_FORMAT = re.compile(r'[%YmdQVG"年月日第季度周/. -]+')


class _Refused(Exception):
    def __init__(self, reason: str, status: str = "insufficient") -> None:
        super().__init__(reason)
        self.status = status


def assess_unregistered_query(
    sql: str,
    contract: QueryContract,
    *,
    evaluation_scope: dict[str, object] | None,
    catalog: SnapshotCatalog | None,
    all_time: bool,
) -> MetricQueryAssessment:
    try:
        if catalog is None:
            raise _Refused("查询契约未声明指标定义引用。")
        query = _Query(sql, catalog)
        query.check_names()
        query.check_outputs()
        query.check_registered_columns()
        query.check_repeated_rows()
        time_column = query.check_time(contract, evaluation_scope, all_time)
        return MetricQueryAssessment(
            status="unregistered",
            reason=UNREGISTERED_REASON,
            definition=None,
            lineage_columns=tuple(sorted(query.physical_columns())),
            scope_time_column=time_column,
        )
    except _Refused as refusal:
        return MetricQueryAssessment(refusal.status, str(refusal), None, ())
    except (SqlglotError, RecursionError):
        return MetricQueryAssessment(
            status="irrelevant",
            reason="无法从候选 SQL 追溯每一列的来源。",
            definition=None,
            lineage_columns=(),
        )


def _shown(node: exp.Expression) -> str:
    text = node.sql(dialect="postgres")
    return text if len(text) <= 80 else text[:80] + "…"


class _Query:
    """One SELECT with every column traced to the table or subquery it comes from."""

    def __init__(self, sql: str, catalog: SnapshotCatalog) -> None:
        if len(sql) > _MAX_SQL_LENGTH:
            raise _Refused("SQL 太长，请简化。")
        statements = sqlglot.parse(sql, read="postgres")
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            raise _Refused("只接受单条 SELECT。", "irrelevant")
        with_ = statements[0].args.get("with_")
        if statements[0].find(exp.SetOperation) or (with_ and with_.args["recursive"]):
            raise _Refused("未登记口径的查询不支持 UNION 等集合运算和递归。")
        statement = qualify(
            statements[0],
            schema={
                table: dict.fromkeys(columns, "unknown")
                for table, columns in catalog.tables.items()
            },
            dialect="postgres",
            quote_identifiers=False,
        )
        root = build_scope(statement)
        assert isinstance(statement, exp.Select) and root is not None
        self.catalog = catalog
        self.statement = statement
        self.scopes = {id(scope.expression): scope for scope in root.traverse()}
        self._terms: dict[int, set[str]] = {}
        self.selects = list(statement.find_all(exp.Select))
        # A subquery in a condition picks rows; what it selects is never shown.
        self.reported = [
            select
            for select in self.selects
            if select.find_ancestor(exp.Where, exp.Having, exp.Exists) is None
        ]

    # Where values come from.

    def tables(self, select: exp.Select) -> dict[str, str]:
        """alias -> table, for the physical tables this SELECT reads itself."""
        return {
            alias: source.name
            for alias, (_, source) in self.scopes[id(select)].selected_sources.items()
            if isinstance(source, exp.Table)
        }

    def _source(self, column: exp.Column) -> exp.Table | Scope:
        select = column.find_ancestor(exp.Select)
        scope = self.scopes.get(id(select))
        while scope is not None:
            if column.table in scope.selected_sources:
                source = scope.selected_sources[column.table][1]
                if isinstance(source, exp.Table) or isinstance(
                    source.expression, exp.Select
                ):
                    return source
                break
            scope = scope.parent
        raise _Refused(f"无法追溯 {_shown(column)} 来自哪张业务表。")

    def origin(self, column: exp.Column) -> str | exp.Expression:
        """The table.column it reads, or the expression a subquery computes it with."""
        source = self._source(column)
        if isinstance(source, exp.Table):
            return f"{source.name}.{column.name}"
        for projection in source.expression.selects:
            if projection.alias_or_name == column.name:
                return projection.unalias()
        raise _Refused(f"无法追溯 {_shown(column)} 来自哪张业务表。")

    def physical_columns(self) -> set[str]:
        found = set()
        for select in self.selects:
            aliases = self.tables(select)
            found |= {
                f"{aliases[column.table]}.{column.name}"
                for column in select.find_all(exp.Column)
                if column.table in aliases
            }
        return found

    def terms(self, node: exp.Expression) -> set[str]:
        """The physical columns a value adds up, through subqueries; a product or a
        ratio is a figure of its own, and SUM or AVG inside is judged by itself."""
        parts: list[exp.Expression] = []
        if isinstance(node, exp.Column):
            origin = self.origin(node)
            if isinstance(origin, str):
                return {origin}
            # Remembered: a chain of CTEs naming one column twice doubles each step.
            if id(origin) not in self._terms:
                self._terms[id(origin)] = self.terms(origin)
            return self._terms[id(origin)]
        if isinstance(node, (exp.Add, exp.Sub)):
            parts = [node.this, node.expression]
        elif isinstance(node, exp.Case):
            parts = _branches(node)
        elif isinstance(node, exp.Distinct):
            parts = node.expressions
        elif isinstance(node, exp.Subquery):
            parts = [value.unalias() for value in node.this.selects]
        elif isinstance(
            node,
            (exp.Paren, exp.Cast, exp.Round, exp.Nullif, exp.Min, exp.Max)
            + (exp.Filter, exp.Window),
        ):
            parts = [node.this]
        return set().union(*map(self.terms, parts))

    # The checks.

    def check_names(self) -> None:
        if reason := misnamed_unit_reason(self.statement):
            raise _Refused(reason)
        for projection in self.statement.selects:
            name = projection.alias_or_name.strip()
            value = projection.unalias()
            if isinstance(value, exp.Column) and self.origin(value) in {
                f"{table}.{name}" for table in self.catalog.tables
            }:
                continue  # the raw column under its own name, one row's value
            if name.lower() in REGISTERED_COLUMN_NAMES:
                raise _Refused(
                    f"列名 {name} 是登记指标的名字：请在 metric_definition_ref 声明该指标，"
                    "或换一个能区分的列名。"
                )

    def check_outputs(self) -> None:
        for select in self.reported:
            for projection in select.selects:
                self._figure(projection.unalias())

    def _figure(self, node: exp.Expression) -> None:
        """Refuse an output that is not a column, an aggregate, or a plain figure of
        them: a constant, or a value scaled by one, is nothing the data says."""
        if isinstance(node, exp.Column):
            self._source(node)
        elif (
            isinstance(node, (exp.Paren, exp.Cast))
            or (isinstance(node, exp.Round) and _keeps_whole_digits(node))
            or isinstance(node, exp.Nullif)
            and _is_zero(node.expression)
        ):
            self._figure(node.this)
        elif isinstance(node, (exp.TimestampTrunc, exp.DateTrunc, exp.TimeToStr)) and (
            "format" not in node.args
            or _DATE_FORMAT.fullmatch(node.args["format"].name)
        ):
            self._date(node.this)
        elif isinstance(node, exp.Extract):
            self._date(node.expression)
        elif isinstance(node, exp.Mul):
            self._product(node)
        elif isinstance(node, (exp.Add, exp.Sub)):
            self._figure(node.this)
            self._figure(node.expression)
        elif isinstance(node, exp.Div) and node.expression.find(exp.Div) is None:
            if loses_decimals(node, self._aliases(node), strict=True):
                raise _Refused(INTEGER_DIVISION_REASON)
            self._figure(node.this)
            self._figure(node.expression)
        elif (
            isinstance(node, exp.Filter)
            or isinstance(node, exp.Window)
            and (is_plain_window(node) and is_denominator(node))
        ):
            self._figure(node.this)
        elif isinstance(node, exp.Case):
            for value in _branches(node):
                self._figure(value)
        elif isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select):
            pass  # its own outputs are among the reported ones
        elif isinstance(node, (exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Count)):
            self._aggregated(node)
        else:
            raise _Refused(
                f"输出列 {_shown(node)} 不是业务列、聚合或它们的差额和比率；"
                "不要写常数、乘系数、补 0 或用其他函数改写数值。"
            )

    def _date(self, node: exp.Expression) -> None:
        while isinstance(node, (exp.Cast, exp.TimestampTrunc, exp.DateTrunc)):
            node = node.this
        if not isinstance(node, exp.Column):
            raise _Refused(f"{_shown(node)} 不是日期列。")
        self._source(node)

    def _product(self, node: exp.Mul) -> None:
        if scales_a_ratio(node):
            self._figure(node.expression if is_number(node.this) else node.this)
            return
        for side in (node.this, node.expression):
            # AVG(x) * COUNT(x) is SUM(x) under another name, also across subqueries.
            if side.find(exp.AggFunc, exp.Subquery) or not all(
                isinstance(self.origin(column), str)
                for column in side.find_all(exp.Column)
            ):
                raise _Refused(f"{_shown(node)} 把汇总结果相乘，请直接汇总业务列。")
            self._figure(side)

    def _aggregated(self, node: exp.Expression) -> None:
        argument = node.this
        if isinstance(node, exp.Count):
            if isinstance(argument, exp.Star) or _is_one(argument):
                return
            if isinstance(argument, exp.Distinct):
                for value in argument.expressions:
                    self._figure(value)
                return
        if isinstance(argument, exp.AggFunc):
            if not is_plain_window(node.parent) or not isinstance(node, exp.Sum):
                raise _Refused(f"不支持嵌套聚合 {_shown(node)}。")
            self._figure(argument)
            return
        if isinstance(argument, exp.Case) and isinstance(node, (exp.Sum, exp.Count)):
            # Counting rows: THEN 1, and ELSE 0 in a SUM only (COUNT would count it).
            default = argument.args.get("default")
            if all(_is_one(item.args["true"]) for item in argument.args["ifs"]) and (
                default is None
                or isinstance(default, exp.Null)
                or (isinstance(node, exp.Sum) and _is_zero(default))
            ):
                return
        self._figure(argument)

    def _aliases(self, node: exp.Expression) -> dict[str, str]:
        select = node.find_ancestor(exp.Select)
        assert select is not None
        return self.tables(select)

    def check_registered_columns(self) -> None:
        """Leaving out the reference is no way around a registered definition."""
        for node in self.statement.find_all(exp.Sum, exp.Avg):
            function = "SUM" if isinstance(node, exp.Sum) else "AVG"
            columns = set(self.terms(node.this))
            self._refuse_registered(
                node,
                [
                    metric
                    for metric in METRIC_DEFINITIONS.values()
                    if metric.aggregate_function == function
                    and metric.aggregate_source_column in columns
                ],
            )
        for select in self.reported:
            aliases = self.tables(select)
            for node in select.find_all(exp.Count):
                if node.find_ancestor(exp.Select) is not select or isinstance(
                    node.parent, exp.Filter
                ):
                    continue
                argument = node.this
                if isinstance(argument, exp.Star) or _is_one(argument):
                    counted = {f"{table}.id" for table in aliases.values()}
                elif isinstance(argument, (exp.Column, exp.Distinct)):
                    counted = set(self.terms(argument))
                else:
                    continue  # COUNT(CASE ...) is its own figure
                self._refuse_registered(
                    node,
                    [
                        metric
                        for metric in METRIC_DEFINITIONS.values()
                        if metric.aggregate_function == "COUNT"
                        and metric.aggregate_source_column in counted
                        # Without its filter it counts something else, e.g. orders
                        # of every status.
                        and all(
                            _has_required_equality(select, aliases, column, value)
                            for column, value in metric.mandatory_equals
                        )
                    ],
                )

    def _refuse_registered(
        self, node: exp.Expression, metrics: list[MetricDefinition]
    ) -> None:
        names = "、".join(
            f"{metric.reference}（{metric.display_name}）"
            for metric in metrics
            if not metric.on_request
        )
        if names:
            raise _Refused(
                f"{_shown(node)} 汇总的是登记指标 {names} 的列：请在 "
                "metric_definition_ref 声明对应指标，并按它的聚合、固定筛选和业务时间列查询。"
            )

    def check_repeated_rows(self) -> None:
        """A join may repeat rows; SUM, AVG and COUNT must prove that it does not."""
        for select in self.reported:
            tables = self.tables(select)
            joined = bool(select.args.get("joins"))
            for node in select.find_all(exp.Sum, exp.Avg, exp.Count):
                if node.find_ancestor(exp.Select) is not select or _is_count_distinct(
                    node
                ):
                    continue
                if not joined:
                    if not self._rows_once(select):
                        raise _Refused(
                            f"{_shown(node)} 汇总的子查询里有关联，行可能重复；"
                            "请先按最终粒度汇总再关联。"
                        )
                    continue
                read = {
                    tables.get(column.table) for column in node.find_all(exp.Column)
                }
                if (
                    not read
                    or None in read
                    or len(tables) != len(self.scopes[id(select)].selected_sources)
                    or len(set(tables.values())) != len(tables)
                ):
                    raise _Refused(
                        f"{_shown(node)} 和关联写在同一层，无法确认行不重复；计数请写 "
                        "COUNT(DISTINCT 表.主键)，求和请先在单独的子查询里汇总。"
                    )
                repeated = [
                    _fan_out_tables(node, str(table), self.catalog) for table in read
                ]
                if all(repeated):
                    raise _Refused(
                        f"{_shown(node)} 因关联 {'、'.join(repeated[0])} 而重复计算；"
                        "请先汇总再关联。"
                    )

    def _rows_once(self, select: exp.Select) -> bool:
        """The one source of a SELECT without joins gives each of its rows once."""
        for _, source in self.scopes[id(select)].selected_sources.values():
            if isinstance(source, exp.Table):
                continue
            inner = source.expression
            if inner.args.get("group") or inner.args.get("distinct"):
                continue
            if inner.args.get("joins") or not self._rows_once(inner):
                return False
        return True

    def check_time(
        self,
        contract: QueryContract,
        evaluation_scope: dict[str, object] | None,
        all_time: bool,
    ) -> str | None:
        """Rows that happen in time need a time limit, on the column registered for
        them; a planned period must also be the one the query covers."""
        read = {select: set(self.tables(select).values()) for select in self.selects}
        required = {
            _TIME_COLUMNS[table]
            for tables in read.values()
            for table in tables
            if table in _TIME_COLUMNS
        }
        aggregated, shown = self._shown_times()
        if aggregated:
            required = aggregated
        elif shown:
            required = shown
        if all_time and required:
            return min(required)
        time_column = contract.time_scope_column
        if required and (
            time_column not in required or (aggregated and len(aggregated) > 1)
        ):
            raise _Refused(
                "查询契约的 time_scope_column 必须是所查数据的业务时间列："
                + "、".join(sorted(required))
                + ("；时间列不同的数据请分开查。" if len(required) > 1 else "。"),
                "incomplete",
            )
        timed = [
            select
            for select, tables in read.items()
            if time_column and time_column.split(".", 1)[0] in tables
        ]
        if required:
            assert time_column is not None
            for select in timed:
                aliases = self.tables(select)
                if not any(
                    _is_bounded_time_predicate(condition, aliases, time_column)
                    for condition in _scope_time_conditions(
                        select, aliases, time_column
                    )
                ):
                    raise _Refused(
                        f"请用 {time_column} 写明开始和结束日期。", "incomplete"
                    )
            limited = {id(select) for select in timed}
            for select, tables in read.items():
                if tables & _TIME_COLUMNS.keys() and not any(
                    id(inner) in limited for inner in select.find_all(exp.Select)
                ):
                    raise _Refused(
                        f"有一层查询没有用 {time_column} 限定时间：{_shown(select)}",
                        "incomplete",
                    )
        reason = _comparison_scope_reason(
            self.statement,
            aliases={},
            contract=contract,
            evaluation_scope=evaluation_scope,
            safe_aggregates=[select.selects[0] for select in timed],
        )
        if reason is not None:
            raise _Refused(reason, "incomplete")
        return time_column if required or timed else None

    def _shown_times(self) -> tuple[set[str], set[str]]:
        """Time columns of the tables shown aggregates read, and of all shown ones."""
        aggregated: set[str] = set()
        shown: set[str] = set()
        for select in self.reported:
            aliases = self.tables(select)
            for projection in select.selects:
                for node in projection.find_all(exp.Column, exp.Star):
                    tables = (
                        {aliases.get(node.table)}
                        if isinstance(node, exp.Column)
                        else set(aliases.values())
                    )
                    times = {_TIME_COLUMNS[t] for t in tables if t in _TIME_COLUMNS}
                    shown |= times
                    if node.find_ancestor(exp.AggFunc) is not None:
                        aggregated |= times
        return aggregated, shown


def _branches(case: exp.Case) -> list[exp.Expression]:
    """The values a CASE can give, without NULL."""
    values = [item.args["true"] for item in case.args["ifs"]]
    values.append(case.args.get("default"))
    return [
        value
        for value in values
        if value is not None and not isinstance(value, exp.Null)
    ]


def _is_one(node: exp.Expression) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and node.name == "1"


def _is_zero(node: exp.Expression) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and node.name == "0"


def _keeps_whole_digits(node: exp.Round) -> bool:
    """ROUND(x, -6) would show 128 million as 100 million."""
    decimals = node.args.get("decimals")
    return decimals is None or (
        isinstance(decimals, exp.Literal) and decimals.name.isdigit()
    )
