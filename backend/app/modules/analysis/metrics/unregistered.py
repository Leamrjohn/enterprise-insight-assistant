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
    _is_count_distinct,
    _time_bound_flags,
    decimals_of,
    is_denominator,
    is_number,
    is_plain_window,
    is_share_total,
    loses_decimals,
    misnamed_unit_reason,
    scales_a_ratio,
    to_decimal,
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
_QUALIFIERS = re.compile(
    r"[（(][^）)]*[）)]|总|合计|累计|汇总|\s|^(?:total|sum)_|_(?:total|sum)$"
)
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
        self._once: dict[int, bool] = {}
        self._limits: dict[int, set[str]] = {}
        self._shows: dict[int, bool] = {}
        self.selects = list(statement.find_all(exp.Select))
        # A subquery in a condition picks rows; what it selects is never shown.
        self.reported = [
            select
            for select in self.selects
            if select.find_ancestor(exp.Where, exp.Having, exp.Exists) is None
        ]

    # Where values come from.

    def sources(self, select: exp.Select) -> dict[str, exp.Table | Scope]:
        scope = self.scopes.get(id(select))
        if scope is None:  # e.g. a kind of subquery sqlglot gives no scope
            raise _Refused(f"无法追溯这一层查询的来源：{_shown(select)}")
        return {name: source for name, (_, source) in scope.selected_sources.items()}

    def tables(self, select: exp.Select) -> dict[str, str]:
        """alias -> table, for the physical tables this SELECT reads itself."""
        return {
            alias: source.name
            for alias, source in self.sources(select).items()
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
            # 总销售额 and 销售额（元） read as 销售额 too.
            plain = _QUALIFIERS.sub("", name.lower())
            value = projection.unalias()
            if isinstance(value, exp.Column) and self.origin(value) in {
                f"{table}.{name}" for table in self.catalog.tables
            }:
                continue  # the raw column under its own name, one row's value
            if {name.lower(), plain} & REGISTERED_COLUMN_NAMES:
                raise _Refused(
                    f"列名 {name} 是登记指标的名字：请在 metric_definition_ref 声明该指标，"
                    "算的是别的数时，列名要在括号外写明区别（例如含全部状态的）。"
                )

    def check_outputs(self) -> None:
        for select in self.reported:
            for projection in select.selects:
                self._figure(projection.unalias())

    def _figure(self, node: exp.Expression) -> None:
        """Refuse an output that is not a column, an aggregate, or a plain figure of
        them: a constant, or a value scaled by one, is nothing the data says."""
        if isinstance(node, exp.Column):
            self._beside_one_row(node, self._source(node))
        elif (
            isinstance(node, exp.Paren)
            or (isinstance(node, exp.Cast) and _keeps_value(node))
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
        elif isinstance(node, (exp.Add, exp.Sub)) and node.this != node.expression:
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
            and is_share_total(node)
        ):
            self._figure(node.this)
        elif isinstance(node, exp.Case):
            for value in _branches(node):
                self._figure(value)
        elif isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select):
            # Its own outputs are among the reported ones.
            self._subquery(node, node.this)
        elif isinstance(node, (exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Count)):
            self._aggregated(node)
        else:
            raise _Refused(
                f"输出列 {_shown(node)} 不是业务列、聚合或它们的差额和比率；"
                "不要写常数、乘系数、补 0 或用其他函数改写数值。"
            )

    def _beside_one_row(self, column: exp.Column, source: exp.Table | Scope) -> None:
        """A grand total joined to regions would show as each region's figure."""
        select = column.find_ancestor(exp.Select)
        if (
            select is not None
            and isinstance(source, Scope)
            and _is_one_row(source.expression)
            and not is_denominator(column)
            and not all(
                isinstance(other, Scope) and _is_one_row(other.expression)
                for other in self.sources(select).values()
            )
        ):
            raise _Refused(
                f"{_shown(column)} 是整体合计，不能和明细或分组列在一起；"
                "请分开查，或只用作占比的分母。"
            )

    def _subquery(self, node: exp.Subquery, inner: exp.Select) -> None:
        outer = node.find_ancestor(exp.Select)
        if outer is None or not outer.args.get("from_") or is_denominator(node):
            return
        own = {
            alias
            for select in inner.find_all(exp.Select)
            for alias in self.sources(select)
        }
        if all(column.table in own for column in inner.find_all(exp.Column)):
            raise _Refused(
                f"子查询 {_shown(node)} 和外层没有关联，会把同一个数写到每一行；"
                "请分开查，或只用作占比的分母。"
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
            if (
                not is_plain_window(node.parent)
                or not isinstance(node, exp.Sum)
                or _is_count_distinct(argument)
            ):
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
            joined = bool(select.args.get("joins"))
            for node in select.find_all(exp.Sum, exp.Avg, exp.Count):
                if node.find_ancestor(exp.Select) is not select or _is_count_distinct(
                    node
                ):
                    continue
                if joined:
                    self._refuse_repeated(select, node)
                elif not (
                    self._rows_once(select, isinstance(node.this, exp.Star))
                    if isinstance(node, exp.Count)
                    else all(map(self._adds_once, _addends(node)))
                ):
                    raise _Refused(
                        f"{_shown(node)} 汇总的子查询里有关联或去重计数，会重复计算；"
                        "请在关联之前先按最终粒度求和或计数。"
                    )

    def _refuse_repeated(self, select: exp.Select, node: exp.Expression) -> None:
        tables = self.tables(select)
        proven = len(tables) == len(self.sources(select)) and len(
            set(tables.values())
        ) == len(tables)
        # Each part added up must follow the finest table: in subtotal - cost, the
        # subtotal repeats with every item although the cost does not.
        for part in _addends(node):
            read = {tables.get(column.table) for column in part.find_all(exp.Column)}
            if not proven or not read or None in read:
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

    def _adds_once(self, node: exp.Expression) -> bool:
        """The value comes from a table row, or a total, that is read once."""
        if not isinstance(node, exp.Column):
            return all(map(self._adds_once, node.find_all(exp.Column)))
        source = self._source(node)
        if isinstance(source, exp.Table):
            return True
        value = self.origin(node)
        assert isinstance(value, exp.Expression)
        while isinstance(value, (exp.Paren, exp.Cast, exp.Round)):
            value = value.this
        if isinstance(value, (exp.Sum, exp.Count)):
            return not _is_count_distinct(value)
        if source.expression.args.get("joins") or isinstance(value, exp.Avg):
            return False
        if id(value) not in self._once:
            self._once[id(value)] = all(map(self._adds_once, _addends(value)))
        return self._once[id(value)]

    def _rows_once(self, select: exp.Select, whole_rows: bool) -> bool:
        """COUNT over a subquery: its groups are distinct rows, but one column of
        them may repeat once tables were joined."""
        for source in self.sources(select).values():
            if isinstance(source, exp.Table):
                continue
            inner = source.expression
            if inner.args.get("joins"):
                if not whole_rows or not inner.args.get("group"):
                    return False
            elif not self._rows_once(inner, whole_rows):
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
        table = (time_column or "").split(".", 1)[0]
        bounded = (
            bool(timed)
            and all(
                alias in self._limited(select, str(time_column))
                for select in timed
                for alias, name in self.tables(select).items()
                if name == table
            )
            and any(
                self._shows_limited(output, str(time_column))
                for output in self.statement.selects
            )
        )
        if required:
            if not bounded:
                raise _Refused(
                    f"请用 {time_column} 写明开始和结束日期，并输出这段时间内的数据"
                    "（LEFT JOIN 不会去掉左表里期间外的行）。",
                    "incomplete",
                )
            for select in self.selects:
                self._check_limited(select, str(time_column))
        reason = _comparison_scope_reason(
            self.statement,
            aliases={},
            contract=contract,
            evaluation_scope=evaluation_scope,
            safe_aggregates=[select.selects[0] for select in timed],
        )
        if reason is not None:
            raise _Refused(reason, "incomplete")
        # None makes the report say that no time limit was used.
        return time_column if bounded else None

    def _check_limited(self, select: exp.Select, time_column: str) -> None:
        limited = self._limited(select, time_column)
        for alias, table in self.tables(select).items():
            if table in _TIME_COLUMNS and alias not in limited:
                raise _Refused(
                    f"有一层查询没有用 {time_column} 限定 {table}：{_shown(select)}",
                    "incomplete",
                )
        if not limited:
            return
        sources = set(self.sources(select))
        for node in select.find_all(exp.AggFunc):
            if node.find_ancestor(exp.Select) is not select:
                continue
            read = {column.table for column in node.find_all(exp.Column)} & sources
            if not (read or sources) <= limited:
                raise _Refused(
                    f"{_shown(node)} 还算进了没有用 {time_column} 限定的行；"
                    "请只汇总期间内的数据，或改用内连接。",
                    "incomplete",
                )

    def _limited(self, select: exp.Select, time_column: str) -> set[str]:
        """The sources of one SELECT whose rows all belong to the time limit.

        It starts at the time table's own condition, or at a subquery that is limited
        as a whole, and follows keys: orders of August -> their items, customers.
        LEFT JOIN passes it to the joined side only; NOT, OR and a CTE that is not
        joined pass nothing.
        """
        if id(select) in self._limits:
            return self._limits[id(select)]
        found = self._limits[id(select)] = set()
        joins = select.args.get("joins") or []
        if any(join.side and join.side.upper() != "LEFT" for join in joins):
            return found
        time_table = time_column.split(".", 1)[0]
        tables = self.tables(select)
        filters = _conjuncts(select.args.get("where"))
        outer: dict[str, list[exp.Expression]] = {}
        for join in joins:
            if join.side:
                outer[join.this.alias_or_name] = _conjuncts(join.args.get("on"))
            else:
                filters += _conjuncts(join.args.get("on"))

        # column = column terms, as (from, to): the limit passes from -> to.
        links = [
            pair for term in filters if isinstance(term, exp.EQ) for pair in _ways(term)
        ]
        for alias, source in self.sources(select).items():
            on = outer.get(alias, [])
            # WHERE also drops the rows LEFT JOIN kept without a match.
            by_where = _is_bounded(filters, alias, time_column)
            if (
                self._all_limited(source.expression, time_column)
                if isinstance(source, Scope)
                else source.name == time_table
                and (by_where or _is_bounded(on, alias, time_column))
            ):
                found.add(alias)
            links += [
                (here, there)
                for term in on
                if isinstance(term, exp.EQ)
                for here, there in _ways(term)
                if (alias in found and by_where)
                or (isinstance(there, exp.Column) and there.table == alias)
            ]

        def reach(here: exp.Expression, there: exp.Expression) -> bool:
            if (
                not isinstance(there, exp.Column)
                or there.table in found
                # Joined to itself, the time table needs a condition for each name.
                or tables.get(there.table) in (None, time_table)
                or not self._follows_key(
                    here, tables[there.table], there.name, time_table
                )
            ):
                return False
            found.add(there.table)
            return True

        for term in filters:
            query = term.args.get("query") if isinstance(term, exp.In) else None
            inner = query.unnest() if query is not None else None
            if isinstance(term, exp.Exists):
                inner = term.this.unnest()
            if (
                not isinstance(inner, exp.Select)
                or not self._all_limited(inner, time_column)
                or _is_one_row(inner)  # EXISTS (SELECT COUNT(*) ...) is always true
            ):
                continue
            if isinstance(term, exp.In):
                reach(inner.selects[0].unalias(), term.this)
                continue
            for pair in _conjuncts(inner.args.get("where")):
                if isinstance(pair, exp.EQ):
                    for here, there in _ways(pair):
                        reach(here, there)
        while any(
            reach(here, there)
            for here, there in links
            if isinstance(here, exp.Column) and here.table in found
        ):
            pass  # one step can open another: orders -> items -> products
        return found

    def _all_limited(self, select: exp.Expression, time_column: str) -> bool:
        if not isinstance(select, exp.Select):
            return False
        sources = set(self.sources(select))
        return bool(sources) and sources == self._limited(select, time_column)

    def _follows_key(
        self, here: exp.Expression, table: str, column: str, time_table: str
    ) -> bool:
        """Joined on `here`, the rows of `table` are the parents of limited rows, or
        belong to one row of the time table.  A product sold in August leads to the
        product, not to the items of every month."""
        origin: str | exp.Expression = here
        while isinstance(origin, exp.Column):
            origin = self.origin(origin)
        if not isinstance(origin, str):
            return False
        name, _, key = origin.partition(".")
        targets = {
            (parent, parent_key)
            for child, child_key, parent, parent_key in self.catalog.joins
            if (child, child_key) == (table, column) and parent == time_table
        }
        is_parent = any(join[2:] == (table, column) for join in self.catalog.joins)
        return (
            (name, key, table, column) in self.catalog.joins
            or (name, key) in targets
            or ((name, key) == (table, column) and (is_parent or bool(targets)))
        )

    def _shows_limited(self, node: exp.Expression, time_column: str) -> bool:
        """An output reads limited rows, itself or through the subquery it names."""
        if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select):
            return any(
                self._shows_limited(output, time_column) for output in node.this.selects
            )
        select = node.find_ancestor(exp.Select)
        if isinstance(node, exp.Count) and node.find(exp.Column) is None:
            return select is not None and self._all_limited(select, time_column)
        if isinstance(node, exp.Column):
            if select is None or node.table not in self.sources(select):
                return False
            if node.table in self._limited(select, time_column):
                return True
            origin = self.origin(node)
            if isinstance(origin, str):
                return False
            if id(origin) not in self._shows:
                self._shows[id(origin)] = self._shows_limited(origin, time_column)
            return self._shows[id(origin)]
        return any(
            self._shows_limited(child, time_column) for child in node.iter_expressions()
        )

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


def _conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    if isinstance(node, (exp.Where, exp.Paren)):
        return _conjuncts(node.this)
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    return [] if node is None else [node]


def _ways(term: exp.EQ) -> list[tuple[exp.Expression, exp.Expression]]:
    return [(term.this, term.expression), (term.expression, term.this)]


def _is_bounded(terms: list[exp.Expression], alias: str, time_column: str) -> bool:
    """The terms give this alias a start and an end that are not another column.
    EXTRACT(MONTH ...) = 8 is the August of every year."""
    table = time_column.split(".", 1)[0]
    flags = [
        _time_bound_flags(term, {alias: table}, time_column)
        for term in terms
        if all(column.table == alias for column in term.find_all(exp.Column))
        and all(part.name.upper() == "YEAR" for part in term.find_all(exp.Extract))
        and all(
            "Y" in str(part.args.get("format")).upper()
            for part in term.find_all(exp.TimeToStr)
        )
    ]
    return any(low for low, _ in flags) and any(high for _, high in flags)


def _branches(case: exp.Case) -> list[exp.Expression]:
    """The values a CASE can give, without NULL."""
    values = [item.args["true"] for item in case.args["ifs"]]
    values.append(case.args.get("default"))
    return [
        value
        for value in values
        if value is not None and not isinstance(value, exp.Null)
    ]


_WHOLE_TYPES = {
    exp.DataType.Type.INT,
    exp.DataType.Type.BIGINT,
    exp.DataType.Type.SMALLINT,
}
_PLAIN_TYPES = {
    exp.DataType.Type.DATE,
    exp.DataType.Type.TIMESTAMP,
    exp.DataType.Type.TIMESTAMPTZ,
    exp.DataType.Type.TEXT,
    exp.DataType.Type.VARCHAR,
}


def _keeps_value(cast: exp.Cast) -> bool:
    """x::varchar(2) shows 128000 as 12, and a share cast to an integer is 0."""
    if cast.to.this in _PLAIN_TYPES:
        return not cast.to.expressions
    if cast.to.this in _WHOLE_TYPES:
        return isinstance(cast.this, (exp.Count, exp.Extract))
    return to_decimal(cast)


def _is_one_row(select: exp.Expression) -> bool:
    return (
        isinstance(select, exp.Select)
        and not select.args.get("group")
        and any(
            node.find_ancestor(exp.Window) is None
            for output in select.selects
            for node in output.find_all(exp.AggFunc)
        )
    )


def _addends(node: exp.Expression) -> list[exp.Expression]:
    if isinstance(node, (exp.Add, exp.Sub)):
        return _addends(node.this) + _addends(node.expression)
    if isinstance(node, exp.Case):
        return [part for value in _branches(node) for part in _addends(value)]
    if isinstance(node, (exp.Paren, exp.Cast, exp.Round, exp.Nullif, exp.AggFunc)):
        return _addends(node.this)
    return [node]


def _is_one(node: exp.Expression) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and node.name == "1"


def _is_zero(node: exp.Expression) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and node.name == "0"


def _keeps_whole_digits(node: exp.Round) -> bool:
    """ROUND(x, -6) shows 128 million as 100 million, ROUND(3 / 10.0) shows 0."""
    decimals = decimals_of(node)
    return decimals is not None and (
        decimals >= 2
        or node.this.find(exp.Div) is None
        or node.this.find(exp.Mul) is not None  # a percentage, checked by itself
    )
