"""Deterministic metric, time, unit, and SQL-lineage validation."""

import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from itertools import count

import sqlglot
from app.core.config.snapshot import runtime_settings
from app.modules.analysis.catalog.semantic_catalog import (
    BUSINESS_JOINS,
    BUSINESS_TABLES,
)
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_catalog import (
    METRIC_DEFINITIONS,
    UNIT_CONVERSIONS,
    USABLE_METRIC_STATUSES,
    MetricDefinition,
    MetricUnit,
    get_metric_definition,
    named_unit,
)
from sqlglot import exp
from sqlglot.errors import ParseError, SqlglotError


@dataclass(frozen=True)
class MetricQueryAssessment:
    status: str
    reason: str
    definition: MetricDefinition | None
    lineage_columns: tuple[str, ...]
    # Set only when several declared metrics all passed; definition is then None.
    definitions: tuple[MetricDefinition, ...] = ()
    # W2-0: the time column an unregistered query is limited by.
    scope_time_column: str | None = None
    # W2-0: shown aggregates that no declared metric covers.
    undeclared: frozenset[str] = frozenset()
    # W2-0: a column shows the metric in another unit; its name says which.
    converted: bool = False
    # The SQL cannot even be tokenized: never run it, whichever gates are on.
    unreadable: bool = False

    @property
    def usable(self) -> bool:
        """The query may run and its rows may be stated, marked if unregistered."""
        return self.status in USABLE_METRIC_STATUSES

    @property
    def _metrics(self) -> tuple[MetricDefinition, ...]:
        return self.definitions or ((self.definition,) if self.definition else ())

    @property
    def reference(self) -> str | None:
        return ",".join(metric.reference for metric in self._metrics) or None

    @property
    def unit(self) -> MetricUnit | None:
        """The unit all metrics share, if they share one."""
        if self.converted:
            return None
        units: set[MetricUnit] = {metric.unit for metric in self._metrics}
        return units.pop() if len(units) == 1 else None

    @property
    def time_column(self) -> str | None:
        if self._metrics:
            return self._metrics[0].time_column
        return self.scope_time_column

    @property
    def time_semantics(self) -> str | None:
        return self._metrics[0].time_semantics if self._metrics else None


@dataclass(frozen=True)
class _CtePkPassthrough:
    """Single-table CTE explicitly projecting a COUNT metric's PK with mandatory filters."""

    cte_name: str
    base_table: str
    select: exp.Select
    aliases: dict[str, str]
    pk_columns: frozenset[str]
    verbatim_columns: frozenset[str]


@dataclass(frozen=True)
class _SourceLeaf:
    index: int
    alias: str
    name: str
    is_table: bool
    subquery: exp.Select | None = None


@dataclass(frozen=True)
class _JoinStep:
    left: "_SourceLeaf | _JoinStep"
    right: "_SourceLeaf | _JoinStep"
    join: exp.Join


@dataclass(frozen=True)
class _StepInfo:
    node: "_JoinStep"
    left_slots: frozenset[str]
    right_slots: frozenset[str]
    side: str
    eqs: list["Equality"]


_RelationNode = _SourceLeaf | _JoinStep
_DERIVED_QUERY = (exp.Select, exp.SetOperation, exp.Values)


def _unwrapped_subquery_body(subquery: exp.Subquery) -> exp.Expression:
    inner: exp.Expression = subquery.this
    while isinstance(inner, exp.Subquery) and not inner.args.get("joins"):
        inner = inner.this
    return inner


def _is_derived_subquery(subquery: exp.Subquery) -> bool:
    return isinstance(_unwrapped_subquery_body(subquery), _DERIVED_QUERY)


def _build_relation_node(expr: exp.Expression, indices: "count[int]") -> _RelationNode:
    if isinstance(expr, exp.Paren) or (
        isinstance(expr, exp.Subquery) and not _is_derived_subquery(expr)
    ):
        node = _build_relation_node(expr.this, indices)
    else:
        is_table = isinstance(expr, exp.Table)
        alias = expr.alias_or_name
        name = expr.name if is_table else (alias or expr.sql(dialect="postgres")[:40])
        subquery: exp.Select | None = None
        if isinstance(expr, exp.Subquery) and not expr.alias_column_names:
            inner = _unwrapped_subquery_body(expr)
            if isinstance(inner, exp.Select):
                subquery = inner
        node = _SourceLeaf(
            index=next(indices),
            alias=alias,
            name=name,
            is_table=is_table,
            subquery=subquery,
        )
    for join in expr.args.get("joins") or []:
        node = _JoinStep(
            left=node, right=_build_relation_node(join.this, indices), join=join
        )
    return node


def _select_relation_tree(scope: exp.Select) -> _RelationNode | None:
    from_ = scope.args.get("from_")
    if from_ is None:
        return None
    indices = count()
    node = _build_relation_node(from_.this, indices)
    for join in scope.args.get("joins") or []:
        node = _JoinStep(
            left=node, right=_build_relation_node(join.this, indices), join=join
        )
    for lateral in scope.args.get("laterals") or []:
        node = _JoinStep(
            left=node,
            right=_build_relation_node(lateral, indices),
            join=exp.Join(this=lateral),
        )
    return node


def _relation_leaves(node: _RelationNode | None) -> list[_SourceLeaf]:
    if node is None:
        return []
    if isinstance(node, _SourceLeaf):
        return [node]
    return _relation_leaves(node.left) + _relation_leaves(node.right)


def select_joins(scope: exp.Expression) -> list[exp.Join]:
    """All JOINs in one SELECT's own FROM clause, including parenthesized ones."""
    if not isinstance(scope, exp.Select):
        return []

    def walk(node: _RelationNode | None) -> list[exp.Join]:
        if node is None or isinstance(node, _SourceLeaf):
            return []
        return [*walk(node.left), node.join, *walk(node.right)]

    return walk(_select_relation_tree(scope))


def _select_table_aliases(scope: exp.Select) -> dict[str, str]:
    leaves = _relation_leaves(_select_relation_tree(scope))
    counts = Counter(leaf.alias for leaf in leaves if leaf.alias)
    return {
        leaf.alias: leaf.name
        for leaf in leaves
        if leaf.is_table and leaf.alias and counts[leaf.alias] == 1
    }


def _own_scope_aliases(
    scope: exp.Select, cte_names: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Aliases defined in one SELECT, marking non-physical sources as '(name)'."""
    leaves = _relation_leaves(_select_relation_tree(scope))
    counts = Counter(leaf.alias for leaf in leaves if leaf.alias)
    mapping: dict[str, str] = {}
    for leaf in leaves:
        if not leaf.alias:
            mapping[""] = "()"
            continue
        if counts[leaf.alias] > 1 or not leaf.is_table:
            mapping[leaf.alias] = f"({leaf.alias})"
        elif leaf.name in cte_names:
            mapping[leaf.alias] = f"({leaf.name})"
        else:
            mapping[leaf.alias] = leaf.name
    return mapping


def _scope_aliases(
    scope: exp.Select | None, cte_names: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Visible aliases in scope: outer SELECTs first, overridden by inner ones."""
    chain: list[exp.Select] = []
    curr: exp.Expression | None = scope
    while isinstance(curr, exp.Select):
        chain.append(curr)
        curr = curr.find_ancestor(exp.Select)
    merged: dict[str, str] = {}
    for sel in reversed(chain):
        merged.update(_own_scope_aliases(sel, cte_names))
    return merged


def _cte_pk_passthrough_sources(
    statement: exp.Select,
    definition: MetricDefinition,
) -> dict[str, _CtePkPassthrough]:
    """Narrow CTE passthrough for COUNT(cte.pk): single base table, no joins,
    explicit PK projection (no SELECT *), and all mandatory_equals satisfied inside CTE.
    """
    if definition.aggregate_function != "COUNT":
        return {}
    with_ = statement.args.get("with_")
    if not isinstance(with_, exp.With):
        return {}
    agg_table = definition.aggregate_source_column.split(".", 1)[0]
    # A nested WITH may reuse a name; the lookup below goes by name alone.
    defined = Counter(cte.alias_or_name for cte in statement.find_all(exp.CTE))
    result: dict[str, _CtePkPassthrough] = {}
    for cte in with_.expressions:
        cte_select = cte.this
        if not isinstance(cte_select, exp.Select) or defined[cte.alias_or_name] > 1:
            continue
        if select_joins(cte_select):
            continue
        from_ = cte_select.args.get("from_")
        if from_ is None or not isinstance(from_.this, exp.Table):
            continue
        if from_.this.name != agg_table:
            continue
        cte_aliases = {from_.this.alias_or_name: from_.this.name}
        pk_cols: set[str] = set()
        verbatim_cols: set[str] = set()
        for expr in cte_select.expressions:
            target = expr.this if isinstance(expr, exp.Alias) else expr
            out_name = (
                expr.alias
                if isinstance(expr, exp.Alias)
                else (target.name if isinstance(target, exp.Column) else "")
            )
            if not isinstance(target, exp.Column) or not out_name:
                continue
            canon = _canonical_column(target, cte_aliases)
            if canon == definition.aggregate_source_column:
                pk_cols.add(out_name)
            if canon == f"{agg_table}.{target.name}" and out_name == target.name:
                verbatim_cols.add(out_name)
        if not pk_cols:
            continue
        if not all(
            _has_required_equality(cte_select, cte_aliases, col, val)
            for col, val in definition.mandatory_equals
        ):
            continue
        result[cte.alias_or_name] = _CtePkPassthrough(
            cte_name=cte.alias_or_name,
            base_table=agg_table,
            select=cte_select,
            aliases=cte_aliases,
            pk_columns=frozenset(pk_cols),
            verbatim_columns=frozenset(verbatim_cols),
        )
    return result


def assess_metric_query(
    sql: str,
    contract: QueryContract | None,
    *,
    evaluation_scope: dict[str, object] | None = None,
    catalog: SnapshotCatalog | None = None,
    all_time: bool = False,
) -> MetricQueryAssessment:
    """Accept up to three comma-separated metrics, each passing the full check.

    all_time: the user asked for the whole history, so the SQL may leave out the
    metric's time column.  Nothing else is relaxed.
    """
    declared = contract.metric_definition_ref if contract is not None else None
    references = [part.strip() for part in re.split("[,，、]", declared or "")]
    if (
        contract is not None
        and len(references) == 1
        and get_metric_definition(references[0]) is None
        and runtime_settings().metric_gate_relaxed_enabled
    ):
        # Here, not above: that module is built on the checks of this one.
        from app.modules.analysis.metrics.unregistered import (
            assess_unregistered_query,
        )

        return assess_unregistered_query(
            sql,
            contract,
            evaluation_scope=evaluation_scope,
            catalog=catalog,
            all_time=all_time,
        )
    if contract is None or len(references) == 1:
        return _assess_one_metric(
            sql,
            contract,
            evaluation_scope=evaluation_scope,
            catalog=catalog,
            all_time=all_time,
        )
    if len(references) > 3 or "" in references:
        return MetricQueryAssessment(
            status="irrelevant",
            reason="指标引用最多写 3 个，用逗号分隔，且不能留空。",
            definition=None,
            lineage_columns=(),
        )
    assessments = []
    for reference in sorted(set(references)):
        assessment = _assess_one_metric(
            sql,
            contract.model_copy(update={"metric_definition_ref": reference}),
            evaluation_scope=evaluation_scope,
            catalog=catalog,
            all_time=all_time,
        )
        if assessment.status != "supported":
            return assessment
        assessments.append(assessment)
    if len(assessments) == 1:
        return assessments[0]
    return replace(
        assessments[0],
        definition=None,
        definitions=tuple(
            assessment.definition
            for assessment in assessments
            if assessment.definition is not None
        ),
        undeclared=frozenset.intersection(*(item.undeclared for item in assessments)),
        converted=any(item.converted for item in assessments),
    )


def _assess_one_metric(
    sql: str,
    contract: QueryContract | None,
    *,
    evaluation_scope: dict[str, object] | None = None,
    catalog: SnapshotCatalog | None = None,
    all_time: bool = False,
) -> MetricQueryAssessment:
    """Accept only a declared metric whose technical lineage is visible in SQL.

    catalog is the tenant's schema snapshot; its foreign keys and unique columns
    decide which joins can repeat a row (P0-d2).
    """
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
    except (SqlglotError, RecursionError) as error:
        return MetricQueryAssessment(
            status="irrelevant",
            reason="无法从候选 SQL 提取指标血缘。",
            definition=definition,
            lineage_columns=(),
            unreadable=not isinstance(error, (ParseError, RecursionError)),
        )
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return MetricQueryAssessment(
            status="irrelevant",
            reason="指标血缘只接受单条 SELECT。",
            definition=definition,
            lineage_columns=(),
        )
    statement = statements[0]
    cte_names = frozenset(cte.alias_or_name for cte in statement.find_all(exp.CTE))
    # One table may be read twice, e.g. for two periods.
    single_table_query = (
        len({table.alias_or_name for table in statement.find_all(exp.Table)}) == 1
    )
    lineage_columns = tuple(
        sorted(
            {
                col_name
                for column in statement.find_all(exp.Column)
                for col_scope in (column.find_ancestor(exp.Select) or statement,)
                for scope_map in (_scope_aliases(col_scope, cte_names),)
                if (column.table or single_table_query)
                and not (col_name := _canonical_column(column, scope_map)).startswith(
                    "("
                )
                and not col_name.startswith(".")
            }
        )
    )
    limit_reason = _cte_named_as_table_reason(
        cte_names, definition, catalog
    ) or _current_only_reason(statement, definition)
    if limit_reason is not None:
        return MetricQueryAssessment(
            status="insufficient",
            reason=limit_reason,
            definition=definition,
            lineage_columns=lineage_columns,
        )
    if _has_disallowed_no_data_default(statement, cte_names, definition):
        return MetricQueryAssessment(
            status="insufficient",
            reason=f"候选 SQL 未按指标定义聚合：{definition.aggregate_display}",
            definition=definition,
            lineage_columns=lineage_columns,
        )
    passthrough_ctes = _cte_pk_passthrough_sources(statement, definition)
    aggregates = _required_aggregates(
        statement, cte_names, definition, passthrough_ctes=passthrough_ctes
    )
    if not aggregates:
        return MetricQueryAssessment(
            status="insufficient",
            reason=f"候选 SQL 未按指标定义聚合：{definition.aggregate_display}",
            definition=definition,
            lineage_columns=lineage_columns,
        )
    # Every reported metric aggregate must be shown as computed: one honest SUM must
    # not carry a rewritten one (FILTER, * 2, CASE) in another column.
    aggregates = [node for node in aggregates if _is_reported(node)]
    if not aggregates or not all(
        _reported_as_is(
            node,
            _scope_aliases(node.find_ancestor(exp.Select) or statement, cte_names),
            definition.time_column,
            definition.unit,
        )
        for node in aggregates
    ):
        return MetricQueryAssessment(
            status="insufficient",
            reason=(
                f"候选 SQL 改写了指标聚合（FILTER、运算或 CASE 包裹），不是指标定义的 "
                f"{definition.aggregate_display}"
            ),
            definition=definition,
            lineage_columns=lineage_columns,
        )
    aggregate_table = definition.aggregate_source_column.split(".", 1)[0]
    # Every occurrence counts: one honest aggregate must not cover a repeated one.
    repeating_tables = {
        table
        for node in aggregates
        if not _is_count_distinct(node)
        for table in _fan_out_tables(
            node,
            aggregate_table,
            catalog,
            passthrough_ctes=passthrough_ctes,
        )
    }
    if repeating_tables:
        tables = "、".join(sorted(repeating_tables))
        return MetricQueryAssessment(
            status="insufficient",
            reason=(
                f"候选 SQL 在聚合的同一层关联了 {tables}，{aggregate_table} 的一行会被"
                "重复计算；请改用 IN/EXISTS 子查询筛选，或先汇总再关联。"
            ),
            definition=definition,
            lineage_columns=lineage_columns,
        )
    undeclared_reason = _undeclared_aggregate_reason(
        statement, cte_names, definition, declared=aggregates, catalog=catalog
    )
    if undeclared_reason is None:
        undeclared_reason = _integer_division_reason(
            statement, cte_names
        ) or _scaled_figure_reason(statement, catalog)
    if undeclared_reason is None and runtime_settings().metric_gate_relaxed_enabled:
        undeclared_reason = misnamed_unit_reason(statement)
    if undeclared_reason is not None:
        return MetricQueryAssessment(
            status="insufficient",
            reason=undeclared_reason,
            definition=definition,
            lineage_columns=lineage_columns,
        )
    for node in aggregates:
        cte_source = _aggregate_passthrough_cte(node, passthrough_ctes)
        if cte_source is not None:
            # Mandatory filters were already verified inside the single-table CTE.
            continue
        scope = node.find_ancestor(exp.Select) or statement
        scope_aliases = _scope_aliases(scope, cte_names)
        for column, expected_value in definition.mandatory_equals:
            if not _has_required_equality(scope, scope_aliases, column, expected_value):
                return MetricQueryAssessment(
                    status="insufficient",
                    reason=f"候选 SQL 缺少指标定义要求的筛选：{column} = {expected_value}",
                    definition=definition,
                    lineage_columns=lineage_columns,
                )
    required_columns = definition.source_columns
    if all_time:
        required_columns = required_columns - {definition.time_column}
    missing_columns = sorted(required_columns - set(lineage_columns))
    if missing_columns:
        return MetricQueryAssessment(
            status="insufficient",
            reason="候选 SQL 缺少指标定义要求的血缘列：" + "、".join(missing_columns),
            definition=definition,
            lineage_columns=lineage_columns,
        )
    scope_reason = _comparison_scope_reason(
        statement,
        cte_names=cte_names,
        contract=contract,
        evaluation_scope=evaluation_scope,
        safe_aggregates=aggregates,
        passthrough_ctes=passthrough_ctes,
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
        undeclared=_undeclared_figures(statement, aggregates),
        converted=any(map(is_declared_conversion, statement.find_all(exp.Div))),
    )


def _undeclared_figures(
    statement: exp.Select, declared: list[exp.Expression]
) -> frozenset[str]:
    declared_ids = {id(node) for node in declared}
    return frozenset(
        node.sql(dialect="postgres")
        for node in statement.find_all(exp.AggFunc)
        if id(node) not in declared_ids
        and id(node.find_ancestor(exp.AggFunc)) not in declared_ids
        # A total of a declared figure, the denominator of a share.
        and id(node.this) not in declared_ids
        and _is_reported(node)
    )


def _cte_named_as_table_reason(
    cte_names: frozenset[str],
    definition: MetricDefinition,
    catalog: SnapshotCatalog | None,
) -> str | None:
    """A CTE hides the table of its name, but the checks here look keys up by name:
    the CTE's rows would pass for the table's (one per key)."""
    tables = set(BUSINESS_TABLES if catalog is None else catalog.tables)
    tables |= {column.split(".", 1)[0] for column in definition.source_columns}
    # PostgreSQL folds an unquoted name to lower case.
    folded = {table.lower() for table in tables}
    clashes = sorted(name for name in cte_names if name.lower() in folded)
    if not clashes:
        return None
    return f"临时结果名 {'、'.join(clashes)} 与数据表同名，请换一个名字。"


def _current_only_reason(
    statement: exp.Select, definition: MetricDefinition
) -> str | None:
    """Why the SQL asks a current-only metric for an overdue or past balance."""
    # By bare name: an unqualified column in a join has no table to compare.
    used = {column.name.lower() for column in statement.find_all(exp.Column)}
    banned = {name.split(".", 1)[1] for name in definition.forbidden_columns}
    if used & banned:
        return (
            f"{definition.display_name}只算当前未收，不能按 "
            f"{'、'.join(sorted(used & banned))} 计算；逾期余额和截至某日的余额尚未定义。"
        )
    if not definition.requires_start_date:
        return None
    time_table, time_name = definition.time_column.split(".", 1)

    def is_time(node: exp.Expression) -> bool:
        return isinstance(node, exp.Column) and node.name.lower() == time_name

    def qualify(node: exp.Expression) -> exp.Expression:
        return exp.column(time_name, table=time_table) if is_time(node) else node

    conditions = [
        node.this for node in statement.find_all(exp.Where, exp.Having, exp.If)
    ] + [
        join.args["on"] for join in statement.find_all(exp.Join) if join.args.get("on")
    ]
    for condition in conditions:
        if not any(map(is_time, condition.find_all(exp.Column))):
            continue
        has_start, _ = _time_bound_flags(
            condition.copy().transform(qualify), {}, definition.time_column
        )
        if not has_start:
            return (
                f"{definition.display_name}按全部回款扣减，{time_name} 只有截止日期时"
                "算不出截至那天的余额；请写明开始日期，或去掉该条件查当前余额。"
            )
    return None


def _undeclared_aggregate_reason(
    statement: exp.Select,
    cte_names: frozenset[str],
    definition: MetricDefinition,
    *,
    declared: list[exp.Expression],
    catalog: SnapshotCatalog | None,
) -> str | None:
    """Why a shown aggregate the contract does not declare has a wrong number.

    It need not be a registered metric.  It may not sum or count a row twice, nor
    rewrite a registered metric's column.
    shortcut: judges aggregates only; a figure changed in an outer SELECT or a
    literal column needs column-level lineage.
    """
    declared_ids = {id(node) for node in declared}
    declared_table = definition.aggregate_source_column.split(".", 1)[0]
    cte_markers = {f"({name})" for name in cte_names}
    for node in statement.find_all(exp.Sum, exp.Avg, exp.Count):
        if (
            id(node) in declared_ids
            # A part of a declared formula: the formula was matched as a whole.
            or id(node.find_ancestor(exp.AggFunc)) in declared_ids
            or not _is_reported(node)
            or node.find_ancestor(exp.Where, exp.Having) is not None
            # SUM(SUM(x)) OVER (): the inner aggregate is judged by itself.
            or (
                runtime_settings().metric_gate_relaxed_enabled
                and is_plain_window(node.parent)
                # SUM and COUNT are checked by themselves.  One customer, or one order's
                # MAX, in three groups would be added three times.
                and isinstance(node.this, (exp.Sum, exp.Count))
                and not _is_count_distinct(node.this)
            )
        ):
            continue
        if aggregates_outer_rows(node, catalog):
            return OUTER_ROWS_REASON
        scope = node.find_ancestor(exp.Select) or statement
        scope_aliases = _scope_aliases(scope, cte_names)
        columns = _value_columns(node, scope_aliases)
        # Kept short: the advice at the end must survive a length limit.
        figure = node.sql(dialect="postgres")
        if len(figure) > 80:
            figure = figure[:80] + "…"
        if _rewrites_metric_column(node, columns, scope_aliases):
            return (
                f"候选 SQL 中未声明的聚合 {figure} 改写了登记"
                "指标的列（运算、FILTER、COALESCE 或 ELSE 默认值），请按原样聚合。"
            )
        if _is_count_distinct(node):
            continue
        tables = _own_tables(node, scope_aliases, catalog) or {
            column.split(".", 1)[0] for column in columns
        }
        if not tables:
            # COUNT(*) or THEN 1 names no table: it must count the declared metric's rows, or
            # else some table's.  Whether its label fits those rows is not checked.
            tables = set(_own_scope_aliases(scope, cte_names).values())
            if declared_table in tables:
                tables = {declared_table}
        # A CTE's grain is unknown; a formula over tables follows the finest one.
        if not tables or tables & cte_markers:
            continue
        repeated = [_fan_out_tables(node, table, catalog) for table in sorted(tables)]
        if all(repeated):
            return (
                f"候选 SQL 中未声明的聚合 {figure} 因关联 "
                f"{'、'.join(repeated[0])} 而重复计算；请先汇总再关联。"
            )
    return None


def _value_nodes(aggregate: exp.Expression) -> list[exp.Column]:
    """Columns whose value is aggregated; a CASE condition only picks rows."""
    picking = {
        id(column)
        for branch in aggregate.find_all(exp.If)
        for column in branch.this.find_all(exp.Column)
    }
    return [
        column for column in aggregate.find_all(exp.Column) if id(column) not in picking
    ]


def _value_columns(aggregate: exp.Expression, aliases: dict[str, str]) -> set[str]:
    return {_canonical_column(column, aliases) for column in _value_nodes(aggregate)}


def _own_tables(
    aggregate: exp.Expression, aliases: dict[str, str], catalog: SnapshotCatalog | None
) -> set[str]:
    """Tables the aggregated value reads in the aggregate's own FROM.

    That FROM repeats no row of an outer or a deeper query, so their columns must
    not vouch for a formula they share with a repeated one.
    """
    scope = aggregate.find_ancestor(exp.Select)
    tables: set[str] = set()
    for column in _value_nodes(aggregate):
        reader, leaves = _column_source(column, catalog)
        if reader is scope and len(leaves) == 1 and leaves[0].alias:
            tables.add(aliases[leaves[0].alias])
        elif reader is None or reader is scope:
            tables.add(_canonical_column(column, aliases).split(".", 1)[0])
    return tables


OUTER_ROWS_REASON = (
    "候选 SQL 在子查询里汇总外层查询的列，会按外层关联后的行或子查询的行数重复计算；"
    "请把聚合写在读取该表的那一层。"
)


def aggregates_outer_rows(
    aggregate: exp.Expression, catalog: SnapshotCatalog | None = None
) -> bool:
    """The aggregate adds a value of an outer row more than once.

    If it reads outer columns alone, SQL computes it in the outer query, over that
    query's joined rows, or, with a condition on the inner table, adds the outer value
    once per inner row.  Either way the inner FROM says nothing about repeated rows.
    A SUM over both is right only as outer value x inner sum.
    """
    scope = aggregate.find_ancestor(exp.Select)
    if scope is None:
        return False
    whole = aggregate.parent if isinstance(aggregate.parent, exp.Filter) else aggregate
    outer = _enclosing_selects(scope)
    # A subquery inside the aggregate reads its own rows.
    readers: dict[int, exp.Select] = {}
    outside: list[tuple[exp.Select, list[_SourceLeaf]]] = []
    for column in _value_nodes(aggregate) or whole.find_all(exp.Column):
        reader, leaves = _column_source(column, catalog)
        if reader is not None and (reader is scope or id(reader) in outer):
            readers[id(column)] = reader
            if reader is not scope:
                outside.append((reader, leaves))
    if len(outside) == len(readers) or not isinstance(aggregate, exp.Sum):
        return bool(readers) and len(outside) == len(readers)
    if not outside or _picks_one_row(scope, outer, catalog):
        return False
    try:
        terms = _sum_terms(aggregate.this, readers)
    except RecursionError:  # hundreds of parts: too deep to read, so not proven
        return True
    if any(term and id(scope) not in term for term in terms):
        return True
    return not (
        _is_tied_to(scope, outer, catalog)
        or all(
            _is_one_row(leaf, reader) for reader, leaves in outside for leaf in leaves
        )
    )


def _enclosing_selects(select: exp.Select) -> set[int]:
    found: set[int] = set()
    outer = select.find_ancestor(exp.Select)
    while outer is not None:
        found.add(id(outer))
        outer = outer.find_ancestor(exp.Select)
    return found


def _sum_terms(
    node: exp.Expression, readers: dict[int, exp.Select]
) -> set[frozenset[int]]:
    """The SELECTs behind each part a SUM adds up, a product counting as one part.

    p.fee * (1 + i.quantity) adds p.fee by itself too: products are multiplied out.
    A constant part is an empty set; NULL and 0 add nothing.
    """
    if isinstance(node, (exp.Column, exp.Query)):
        columns = node.find_all(exp.Column)
        return {frozenset(id(readers[id(c)]) for c in columns if id(c) in readers)}
    if isinstance(node, exp.Null) or (
        isinstance(node, exp.Literal) and node.name == "0"
    ):
        return set()
    if isinstance(node, exp.Mul):
        right = _sum_terms(node.expression, readers)
        return {one | two for one in _sum_terms(node.this, readers) for two in right}
    if isinstance(node, exp.Div):
        columns = node.expression.find_all(exp.Column)
        below = frozenset(id(readers[id(c)]) for c in columns if id(c) in readers)
        return {term | below for term in _sum_terms(node.this, readers)}
    if isinstance(node, (exp.Add, exp.Sub)):
        return _sum_terms(node.this, readers) | _sum_terms(node.expression, readers)
    if isinstance(node, exp.Case):
        values = [branch.args["true"] for branch in node.args["ifs"]]
        values += [node.args["default"]] if node.args.get("default") else []
        return set().union(*(_sum_terms(value, readers) for value in values))
    parts = [_sum_terms(part, readers) for part in node.iter_expressions()]
    if not parts:
        return {frozenset()}
    # Other arguments are options, such as the digits of ROUND(x, 2).
    return parts[0].union(*({term for term in part if term} for part in parts[1:]))


def _conditions(select: exp.Select) -> list[exp.Expression]:
    """What every row passes: the AND parts of WHERE and of plain inner joins' ON."""
    where = select.args.get("where")
    pending = [where.this] if where is not None else []
    if not {(join.side or "").upper() for join in select_joins(select)} & {
        "RIGHT",
        "FULL",
    }:
        pending += [
            join.args["on"]
            for join in select.args.get("joins") or []
            if join.args.get("on") is not None and not join.side
        ]
    parts = []
    while pending:
        part = pending.pop().unnest()
        if isinstance(part, exp.And):
            pending += [part.this, part.expression]
        else:
            parts.append(part)
    return parts


def _reads_only(
    side: exp.Expression, selects: set[int], catalog: SnapshotCatalog | None
) -> bool:
    readers = {
        id(_reading_select(column, catalog)) for column in side.find_all(exp.Column)
    }
    return bool(readers) and readers <= selects


def _tied_sides(
    select: exp.Select, outer: set[int], catalog: SnapshotCatalog | None
) -> list[exp.Expression]:
    """This SELECT's side of every "own = outer" condition."""
    return [
        own
        for part in _conditions(select)
        if isinstance(part, exp.EQ)
        for own, other in (
            (part.this, part.expression),
            (part.expression, part.this),
        )
        if _reads_only(own, {id(select)}, catalog)
        and _reads_only(other, outer, catalog)
    ]


def _picks_one_row(
    select: exp.Select, outer: set[int], catalog: SnapshotCatalog | None
) -> bool:
    """At most one row for each outer row, such as the only invoice of an order."""
    source = _select_relation_tree(select)
    if not isinstance(source, _SourceLeaf) or not source.is_table:
        return False
    unique = _key_metadata(catalog)[1]
    return any(
        isinstance(own, exp.Column) and (source.name, own.name) in unique
        for own in _tied_sides(select, outer, catalog)
    )


def _is_tied_to(
    select: exp.Select, outer: set[int], catalog: SnapshotCatalog | None
) -> bool:
    """An equality picks the rows of this SELECT that belong to one outer row.

    It may also sit in an IN, EXISTS or FROM subquery.
    shortcut: a range (BETWEEN outer dates) is not read; add it if needed.
    """
    if _tied_sides(select, outer, catalog):
        return True
    for part in _conditions(select):
        if isinstance(part, exp.In) and part.args.get("query") is not None:
            inner = part.args["query"].unnest()
            if (
                _reads_only(part.this, {id(select)}, catalog)
                and isinstance(inner, exp.Select)
                and _is_tied_to(inner, outer, catalog)
            ):
                return True
        elif (
            isinstance(part, exp.Exists)
            and isinstance(part.this, exp.Select)
            and _is_tied_to(part.this, {id(select)}, catalog)
            and _is_tied_to(part.this, outer, catalog)
        ):
            return True
    return not any(join.side for join in select_joins(select)) and any(
        all(
            isinstance(body, exp.Select) and _is_tied_to(body, outer, catalog)
            for body in _source_bodies(leaf, select)
        )
        for leaf in _relation_leaves(_select_relation_tree(select))
    )


def _source_bodies(
    leaf: _SourceLeaf, select: exp.Select
) -> list[exp.Expression | None]:
    """The query behind a source; every CTE of its name, as a nested WITH may reuse it."""
    ctes = select.root().find_all(exp.CTE) if leaf.is_table else ()
    return [cte.this for cte in ctes if cte.alias_or_name == leaf.name] or [
        leaf.subquery
    ]


def _is_one_row(leaf: _SourceLeaf, select: exp.Select) -> bool:
    """A total or a list of parameters: its columns are constants, not rows."""
    for body in _source_bodies(leaf, select):
        if not isinstance(body, exp.Select) or _repeats_own_rows(body):
            return False
        limit = body.args.get("limit")
        if not (
            body.args.get("from_") is None
            or _is_one_row_select(body)
            or (limit is not None and limit.expression == exp.Literal.number(1))
        ):
            return False
    return True


def _reading_select(
    column: exp.Column, catalog: SnapshotCatalog | None
) -> exp.Select | None:
    """The nearest enclosing SELECT whose own FROM supplies the column."""
    return _column_source(column, catalog)[0]


def _column_source(
    column: exp.Column, catalog: SnapshotCatalog | None
) -> tuple[exp.Select | None, list[_SourceLeaf]]:
    """That SELECT and its sources that may supply the column."""
    table, name = column.table.lower(), column.name.lower()

    def supplies(leaf: _SourceLeaf) -> bool:
        # COUNT(o) names a whole row of o.
        if leaf.alias.lower() == (table or name):
            return True
        if table:
            return False
        if leaf.subquery is not None:
            names = {shown.lower() for shown in leaf.subquery.named_selects}
            return bool(names & {name, "*"})
        known = catalog.tables.get(leaf.name) if leaf.is_table and catalog else None
        return known is None or name in known

    select = column.find_ancestor(exp.Select)
    while select is not None:
        leaves = _relation_leaves(_select_relation_tree(select))
        if found := [leaf for leaf in leaves if supplies(leaf)]:
            return select, found
        select = select.find_ancestor(exp.Select)
    return None, []


def _rewrites_metric_column(
    aggregate: exp.Expression, columns: set[str], aliases: dict[str, str]
) -> bool:
    """The aggregate changes the number of the one registered column it reads."""
    metrics = [
        metric
        for metric in METRIC_DEFINITIONS.values()
        if columns == {metric.aggregate_source_column}
        and not metric.aggregate_expressions
    ]
    if not metrics:
        return False
    node = aggregate
    if isinstance(aggregate, exp.Count):
        # A conditional count (CASE, FILTER) is its own figure.
        if isinstance(aggregate.parent, exp.Filter):
            node = aggregate.parent
    elif not any(
        _matches_metric_argument(aggregate.this, aliases, metric)
        or _is_valid_conditional_sum_case(aggregate.this, aliases, metric)
        for metric in metrics
    ):
        return True
    # A percentage may scale before dividing: x * 100.0 / y.
    scaled = node.parent
    if (
        not runtime_settings().metric_gate_relaxed_enabled
        and isinstance(scaled, exp.Mul)
        and isinstance(scaled.parent, exp.Div)
        and scaled.arg_key == "this"
        and any(
            isinstance(side, exp.Literal) and side.this in ("100", "100.0")
            for side in (scaled.this, scaled.expression)
        )
    ):
        node = scaled
    return not any(
        _reported_as_is(node, aliases, metric.time_column, metric.unit)
        for metric in metrics
    )


# Wrappers that keep the aggregate's value: display rounding and type casts.
_VALUE_PRESERVING = (exp.Alias, exp.Cast, exp.TryCast, exp.Round, exp.Paren)


def _is_reported(aggregate: exp.Expression) -> bool:
    """The aggregate feeds a SELECT column, not ORDER BY, HAVING or a CASE test."""
    node = aggregate
    while node.parent is not None and not isinstance(node.parent, exp.Select):
        child, node = node, node.parent
        if isinstance(node, exp.If) and child is node.this:
            return False
    return node.arg_key == "expressions"


def _unwrapped(node: exp.Expression) -> exp.Expression:
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    return node


def is_number(node: exp.Expression) -> bool:
    node = _unwrapped(node)
    if isinstance(node, exp.Neg):
        node = _unwrapped(node.this)
    return isinstance(node, exp.Literal) and not node.is_string


def _is_hundred(node: exp.Expression) -> bool:
    node = _unwrapped(node)
    return is_number(node) and node.is_number and Decimal(node.name) == 100


def to_decimal(node: exp.Expression) -> bool:
    """A cast to a number that keeps at least two decimals."""
    if not isinstance(node, exp.Cast):
        return False
    if node.to.this == exp.DataType.Type.DECIMAL:
        sizes = [size.name for size in node.to.expressions]
        return not sizes or (len(sizes) == 2 and sizes[1].isdigit() and sizes[1] >= "2")
    return node.to.this in (exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT)


def decimals_of(node: exp.Round) -> int | None:
    """How many decimals ROUND keeps; None when that is not a plain number."""
    decimals = node.args.get("decimals")
    if decimals is None:
        return 0
    name = decimals.name if isinstance(decimals, exp.Literal) else ""
    return int(name) if name.isdigit() else None


def scales_a_ratio(product: exp.Mul) -> bool:
    """W2-0: x 100 over one whole ratio, once: 100.0 * a / b, a * 100 / b, a / b * 100.

    Not one term of a numerator, nor a denominator: either is another number.
    """
    if _is_hundred(product.this) == _is_hundred(product.expression):
        return False
    figure = product.expression if _is_hundred(product.this) else product.this
    if any(map(_is_hundred, figure.find_all(exp.Literal))):
        return False
    inner = figure
    while (
        isinstance(inner, exp.Paren)
        or to_decimal(inner)
        # Rounded to a whole number first, a share would be 0 or 100.
        or (isinstance(inner, exp.Round) and (decimals_of(inner) or 0) >= 2)
    ):
        inner = inner.this
    if isinstance(inner, exp.Div):
        return True
    top: exp.Expression = product
    while isinstance(top.parent, exp.Paren) or (
        top.parent is not None and to_decimal(top.parent)
    ):
        top = top.parent
    return isinstance(top.parent, exp.Div) and top.arg_key == "this"


def is_plain_window(node: exp.Expression | None) -> bool:
    """A total over a partition; ORDER BY or a frame makes it a running figure."""
    return isinstance(node, exp.Window) and not (
        node.args.get("order") or node.args.get("spec")
    )


def is_denominator(node: exp.Expression) -> bool:
    while isinstance(node.parent, (exp.Nullif, exp.Paren, exp.Cast)):
        if node.arg_key != "this":
            return False
        node = node.parent
    return isinstance(node.parent, exp.Div) and node.arg_key == "expression"


def is_share_total(node: exp.Expression) -> bool:
    """The whole a share is taken of.  A window runs after HAVING, so beside one it
    would add up only the groups that are left."""
    select = node.find_ancestor(exp.Select)
    return (
        is_plain_window(node)
        and is_denominator(node)
        and select is not None
        and not select.args.get("having")
    )


def is_declared_conversion(
    division: exp.Div, units: tuple[MetricUnit, ...] = tuple(UNIT_CONVERSIONS)
) -> bool:
    """SUM(x) / 10000 AS "销售额（万元）": the catalog lists it and the name says so.

    Only in the outermost SELECT, where no further query can rename the column.
    """
    if not runtime_settings().metric_gate_relaxed_enabled:
        return False
    divisor = _unwrapped(division.expression)
    if not is_number(divisor) or not divisor.is_number:
        return False
    node: exp.Expression = division
    while isinstance(node.parent, _VALUE_PRESERVING):
        node = node.parent
    if (
        not isinstance(node, exp.Alias)
        or not isinstance(node.parent, exp.Select)
        or node.parent.parent is not None
    ):
        return False
    return any(
        Decimal(divisor.name) == size and named_unit(node.alias) == name
        for unit in units
        for size, name in UNIT_CONVERSIONS.get(unit, ())
    )


def misnamed_unit_reason(statement: exp.Select) -> str | None:
    """A column called "销售额（万元）" must hold a declared conversion."""
    for projection in statement.expressions:
        if named_unit(projection.alias) and not any(
            map(is_declared_conversion, projection.find_all(exp.Div))
        ):
            return (
                f"列名 {projection.alias} 写了换算单位，但数值没有按指标目录声明的"
                "换算得出；请直接查原单位，列名不要写万元或亿元。"
            )
    return None


# Columns whose sums are known to have decimals, or known not to.
_MONEY_COLUMNS = {
    metric.aggregate_source_column
    for metric in METRIC_DEFINITIONS.values()
    if metric.unit == "CNY"
}
_WHOLE_COLUMNS = {
    metric.aggregate_source_column
    for metric in METRIC_DEFINITIONS.values()
    if metric.unit != "CNY"
}


def loses_decimals(
    division: exp.Div, aliases: dict[str, str], *, strict: bool = False
) -> bool:
    """PostgreSQL divides two integers into an integer: 3 / 10 is 0, not 0.3.

    strict: a column of unknown type counts as an integer too.
    """
    unknown = False
    for side in (division.this, division.expression):
        for node in side.walk(prune=lambda n: isinstance(n, (exp.Where, exp.Select))):
            # COUNT(x::numeric) is an integer all the same.
            if _picks_rows(node, side) or (
                not isinstance(node, exp.Count)
                and isinstance(node.find_ancestor(exp.AggFunc), exp.Count)
            ):
                continue
            if to_decimal(node) or isinstance(node, exp.Avg):
                return False
            if isinstance(node, exp.Literal) and "." in node.name:
                if node.is_number and node.find_ancestor(exp.AggFunc) is None:
                    return False
            elif isinstance(node, exp.Column):
                name = _canonical_column(node, aliases)
                if name in _MONEY_COLUMNS:
                    return False
                unknown = unknown or name not in _WHOLE_COLUMNS
            elif isinstance(node, (exp.Select, exp.Subquery)):
                unknown = True
    return strict or not unknown


def _picks_rows(node: exp.Expression, top: exp.Expression) -> bool:
    """The node sits in a FILTER or CASE condition below top: it is no value."""
    while node is not top and node.parent is not None:
        child, node = node, node.parent
        if isinstance(node, exp.Where) or (
            isinstance(node, exp.If) and child is node.this
        ):
            return True
    return False


INTEGER_DIVISION_REASON = (
    "两个整数相除会丢掉小数，请在除之前把分子写成 ::numeric 或先乘 100.0。"
)


def _integer_division_reason(
    statement: exp.Select, cte_names: frozenset[str]
) -> str | None:
    for division in statement.find_all(exp.Div):
        if (
            division.find_ancestor(exp.Where, exp.Having, exp.Order) is None
            and division.find(exp.AggFunc) is not None
            and loses_decimals(
                division,
                _scope_aliases(
                    division.find_ancestor(exp.Select) or statement, cte_names
                ),
            )
        ):
            return INTEGER_DIVISION_REASON
    return None


def _computed_as(
    column: exp.Column, catalog: SnapshotCatalog | None
) -> list[exp.Expression]:
    """What the subquery or CTE behind a column computes it with; empty if unknown."""
    reader, leaves = _column_source(column, catalog)
    if reader is None or len(leaves) != 1:
        return []
    found = []
    for body in _source_bodies(leaves[0], reader):
        shown = [
            projection.unalias()
            for projection in (body.selects if isinstance(body, exp.Select) else [])
            if projection.alias_or_name.lower() == column.name.lower()
        ]
        if len(shown) != 1:
            return []
        found += shown
    return found


_MAX_LAYERS = 3  # queries a ratio or a date is followed through
_MAX_TRACED = 50  # columns looked up behind one value

# What is behind a column of a query already looked at, by query and column name.
_Traced = dict[tuple[int, str], set[bool | None]]


def _holds_data(
    node: exp.Expression,
    catalog: SnapshotCatalog | None,
    traced: _Traced | None = None,
) -> bool | None:
    """True: a table's value or a row count is in it.  False: only numbers written in
    the SQL, such as 1.1, SUM(10), (SELECT 1.1) or a CTE's column that is one.
    None: it cannot be traced (UNION, VALUES, a CTE that reads its own name)."""
    if node.find(exp.Count) is not None:
        return True
    traced = {} if traced is None else traced
    unknown = False
    for column in node.find_all(exp.Column):
        reader, leaves = _column_source(column, catalog)
        behind: set[bool | None] = set()
        for leaf in leaves if reader is not None else []:
            behind |= _source_data(leaf, reader, column.name.lower(), catalog, traced)
        if behind == {True}:
            return True
        unknown = unknown or behind != {False}
    return None if unknown else False


def _source_data(
    leaf: _SourceLeaf,
    select: exp.Select | None,
    name: str,
    catalog: SnapshotCatalog | None,
    traced: _Traced,
) -> set[bool | None]:
    """_holds_data for one column of a source; empty when it has no such column."""
    if select is None:
        return {None}
    found: set[bool | None] = set()
    for body in _source_bodies(leaf, select):
        if not isinstance(body, exp.Select):
            found.add(True if body is None and leaf.is_table else None)
            continue
        key = (id(body), name)
        if key not in traced:
            if len(traced) >= _MAX_TRACED:
                return {None}
            traced[key] = {None}  # met again below: the query reads its own name
            shown = [
                projection.unalias()
                for projection in body.selects
                if projection.alias_or_name.lower() == name
            ]
            behind = {_holds_data(value, catalog, traced) for value in shown}
            if not shown and body.is_star:
                for inner in _relation_leaves(_select_relation_tree(body)):
                    known = catalog.tables.get(inner.name) if catalog else None
                    if not known or name in known:
                        behind |= _source_data(inner, body, name, catalog, traced)
            traced[key] = behind
        found |= traced[key]
    return found


def _is_one_number(node: exp.Expression) -> bool:
    node = _unwrapped(node)
    return is_number(node) and node.is_number and Decimal(node.name) == 1


def _scaled_figure_reason(
    statement: exp.Select, catalog: SnapshotCatalog | None
) -> str | None:
    """Why a shown figure is no data: a number written in the SQL scales or shifts it.

    Every SELECT and every operation is judged, so MAX(x) * 1.1 stays refused below
    another query or beside a ratio.  A threshold (refund > revenue * 0.1) only picks
    rows.
    shortcut: arithmetic only; a constant hidden in a CASE branch or in another
    function is not read, add it when models write that.
    """
    for node in statement.find_all(
        exp.Mul, exp.Div, exp.Mod, exp.Pow, exp.Add, exp.Sub
    ):
        if not _is_reported(node) or node.find_ancestor(exp.Where, exp.Having):
            continue
        fixed = [
            _holds_data(side, catalog) is False for side in (node.this, node.expression)
        ]
        if fixed[0] == fixed[1]:
            continue
        constant, value = node.this, node.expression
        if fixed[1]:
            constant, value = value, constant
        if not _keeps_the_figure(node, constant, value, catalog):
            figure = node.sql(dialect="postgres")
            if len(figure) > 80:
                figure = figure[:80] + "…"
            return (
                f"候选 SQL 的输出 {figure} 用写死的数字改写了数值；请直接输出原值，"
                "占比写 分子 * 100.0 / 分母，变化率写 (本期 - 上期) * 100.0 / 上期。"
            )
    return None


def _keeps_the_figure(
    node: exp.Expression,
    constant: exp.Expression,
    value: exp.Expression,
    catalog: SnapshotCatalog | None,
) -> bool:
    """The arithmetic with a constant that states no new number, listed."""
    if _is_date_label(node):
        return True
    if isinstance(node, exp.Mul):
        return (
            _is_one_number(constant)
            or (
                _is_hundred(constant)
                and (
                    _is_ratio(value, catalog)
                    # value * 100.0 / total: the division comes after.
                    or (
                        scales_a_ratio(node)
                        and (division := node.find_ancestor(exp.Div)) is not None
                        and bool(_holds_data(value, catalog))
                        and bool(_holds_data(division.expression, catalog))
                    )
                )
            )
            # SUM(hours * r.fee): a rate for each line that a CTE states by name.
            or (
                constant.find(exp.Column) is not None
                and node.find_ancestor(exp.AggFunc) is not None
            )
        )
    if isinstance(node, exp.Div):
        return constant is node.expression and (
            _is_one_number(constant)
            or is_declared_conversion(node)
            # amount * (1 - fee / 100.0): the rate is stored as a percentage.
            or (
                _is_hundred(constant)
                and isinstance(node.parent, (exp.Add, exp.Sub))
                and _is_line_factor(node.parent)
            )
        )
    if isinstance(node, (exp.Add, exp.Sub)):
        return _is_date(constant, catalog) or (
            _is_one_number(constant)
            and (_is_ratio(value, catalog) or _is_line_factor(node))
        )
    return False


def _is_date(
    node: exp.Expression, catalog: SnapshotCatalog | None, depth: int = 0
) -> bool:
    node = node.unnest()
    if isinstance(node, (exp.Min, exp.Max)):
        node = node.this
    if isinstance(node, exp.Column) and depth < _MAX_LAYERS:
        computed = _computed_as(node, catalog)
        return bool(computed) and all(
            _is_date(value, catalog, depth + 1) for value in computed
        )
    return isinstance(node, (exp.Interval, exp.CurrentDate, exp.CurrentTimestamp)) or (
        isinstance(node, exp.Cast)
        and node.to.this
        in (
            exp.DataType.Type.DATE,
            exp.DataType.Type.TIMESTAMP,
            exp.DataType.Type.TIMESTAMPTZ,
        )
    )


def _is_date_label(node: exp.Expression) -> bool:
    """(EXTRACT(MONTH FROM d) - 1) / 3 + 1 names a quarter; it is no figure."""
    columns = list(node.find_all(exp.Column))
    return (
        bool(columns)
        and node.find_ancestor(exp.AggFunc) is None
        and node.find(exp.AggFunc, exp.Window, exp.Query) is None
        and all(column.find_ancestor(exp.Extract) for column in columns)
    )


def _is_line_factor(node: exp.Expression) -> bool:
    """The (1 - discount_rate) of SUM(amount * (1 - discount_rate))."""
    top = node
    while isinstance(top.parent, exp.Paren):
        top = top.parent
    product = top.parent
    if not isinstance(product, exp.Mul) or node.find_ancestor(exp.AggFunc) is None:
        return False
    rates = [side for side in (node.this, node.expression) if not _is_one_number(side)]
    rate = _unwrapped(rates[0]) if len(rates) == 1 else node
    if isinstance(rate, exp.Div) and _is_hundred(rate.expression):
        rate = _unwrapped(rate.this)
    other = product.expression if top is product.this else product.this
    return isinstance(rate, exp.Column) and other.find(exp.Column) is not None


def _is_ratio(
    node: exp.Expression, catalog: SnapshotCatalog | None, depth: int = 0
) -> bool:
    """One figure divided by another, also as a subquery's column.

    What cannot be traced to such a division is no ratio.
    """
    while (
        isinstance(node, exp.Paren)
        or to_decimal(node)
        # Rounded to a whole number first, a share would be 0 or 100.
        or (isinstance(node, exp.Round) and (decimals_of(node) or 0) >= 2)
    ):
        node = node.this
    if isinstance(node, exp.Div):
        return all(_holds_data(side, catalog) for side in (node.this, node.expression))
    if isinstance(node, (exp.Add, exp.Sub)):
        sides = (node.this, node.expression)
        rest = [side for side in sides if not _is_one_number(side)]
        return len(rest) == 1 and _is_ratio(rest[0], catalog, depth)
    if isinstance(node, exp.Case):
        values = [branch.args["true"] for branch in node.args["ifs"]]
        values.append(node.args.get("default") or exp.Null())
        shown = [value for value in values if not isinstance(value, exp.Null)]
        return bool(shown) and all(_is_ratio(value, catalog, depth) for value in shown)
    if isinstance(node, exp.Column) and depth < _MAX_LAYERS:
        computed = _computed_as(node, catalog)
        return bool(computed) and all(
            _is_ratio(value, catalog, depth + 1) for value in computed
        )
    return False


def _reported_as_is(
    aggregate: exp.Expression,
    aliases: dict[str, str],
    time_column: str,
    unit: MetricUnit,
) -> bool:
    """The aggregate reaches its SELECT unchanged, or as a figure derived from aggregates.

    FILTER, arithmetic with constants and CASE wrapping change the number.  A ratio
    (SUM / COUNT, SUM / NULLIF(SUM, 0) or a CASE that returns NULL for a zero
    denominator, optionally * 100) and a difference of aggregates are derived figures.
    A FILTER on the business time column alone splits periods (August vs July), the
    same as SUM(CASE WHEN order_date ... THEN amount END).

    W2-0, when switched on: x 100 over a whole ratio in any order, a window total as
    a denominator, and the unit conversions the catalog declares.
    """
    relaxed = runtime_settings().metric_gate_relaxed_enabled
    node, in_ratio = aggregate, False
    while not isinstance(node.parent, exp.Select):
        child, node = node, node.parent
        if node is None:
            return False
        if isinstance(node, _VALUE_PRESERVING):
            continue
        if isinstance(node, exp.Nullif) and child is node.this:
            continue
        if (
            isinstance(node, exp.Filter)
            and child is node.this
            and _only_time_column(node.expression, aliases, time_column)
        ):
            continue
        if isinstance(node, exp.Sub) and all(
            side.find(exp.AggFunc) is not None for side in (node.this, node.expression)
        ):
            continue
        if isinstance(node, exp.If) and child is node.args.get("true"):
            continue
        if in_ratio and isinstance(node, exp.Case) and _null_guard(node, child):
            continue
        if isinstance(node, exp.Div) and all(
            side.find(exp.AggFunc) is not None for side in (node.this, node.expression)
        ):
            in_ratio = True
            continue
        if relaxed:
            if (
                (isinstance(node, exp.Mul) and scales_a_ratio(node))
                or (isinstance(node, exp.Sum) and is_plain_window(node.parent))
                or is_share_total(node)
                or (
                    isinstance(node, exp.Div)
                    and child is node.this
                    and is_declared_conversion(node, (unit,))
                )
            ):
                continue
            return False
        other = node.expression if child is node.this else node.this
        if (
            in_ratio
            and isinstance(node, exp.Mul)
            and isinstance(other, exp.Literal)
            and other.this == "100"
        ):
            continue
        return False
    return node.arg_key == "expressions"


def _only_time_column(
    condition: exp.Expression, aliases: dict[str, str], time_column: str
) -> bool:
    """AND of bounds on the time column alone (>=, <, BETWEEN dates): a period split."""
    if isinstance(condition, (exp.Where, exp.Paren)):
        return _only_time_column(condition.this, aliases, time_column)
    if isinstance(condition, exp.And):
        return all(
            _only_time_column(side, aliases, time_column)
            for side in (condition.this, condition.expression)
        )
    if isinstance(condition, exp.Between):
        sides = [condition.args.get("low"), condition.args.get("high")]
    elif isinstance(condition, (exp.GTE, exp.GT, exp.LT, exp.LTE, exp.EQ)):
        sides = [condition.expression]
    else:  # OR, IS NULL, functions: not a bound
        return False
    column = condition.this
    return (
        isinstance(column, exp.Column)
        and _canonical_column(column, aliases) == time_column
        and all(_is_constant_date(side) for side in sides)
    )


def _is_constant_date(node: exp.Expression | None) -> bool:
    """A literal, optionally cast (DATE '2025-08-01', '2025-08-01'::date)."""
    while isinstance(node, exp.Cast):
        node = node.this
    return isinstance(node, exp.Literal)


def _null_guard(case: exp.Case, branch: exp.Expression) -> bool:
    """Every branch of the CASE except the one carrying the ratio returns NULL."""
    values = [item.args.get("true") for item in case.args.get("ifs") or []]
    values.append(case.args.get("default"))
    return all(
        value is None or isinstance(value, exp.Null)
        for value in values
        if value is not branch and value is not branch.args.get("true")
    )


def _comparison_scope_reason(
    statement: exp.Select,
    *,
    cte_names: frozenset[str],
    contract: QueryContract,
    evaluation_scope: dict[str, object] | None,
    safe_aggregates: list[exp.Expression] | None = None,
    passthrough_ctes: dict[str, _CtePkPassthrough] | None = None,
) -> str | None:
    """Require a frozen two-month scope to bound every metric-aggregate scope."""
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
    single = None if match is not None else _single_period_months(period)
    if match is None and single is None:
        return None
    if match is not None:
        current = f"{match.group(1)}-{match.group(2)}"
        comparison = f"{match.group(3)}-{match.group(4)}"
    else:
        assert single is not None
        comparison, current = single
    time_col = contract.time_scope_column
    if not time_col:
        return "候选 SQL 未在 WHERE 条件中使用冻结的业务时间列。"

    cte_map = passthrough_ctes or {}
    metric_scopes: list[tuple[exp.Select, dict[str, str]]] = []
    seen_scope_ids: set[int] = set()
    for node in safe_aggregates or []:
        cte_source = _aggregate_passthrough_cte(node, cte_map)
        if cte_source is not None:
            scope_sel, scope_aliases = cte_source.select, cte_source.aliases
        else:
            scope_sel = node.find_ancestor(exp.Select) or statement
            scope_aliases = _scope_aliases(scope_sel, cte_names)
        if id(scope_sel) not in seen_scope_ids:
            seen_scope_ids.add(id(scope_sel))
            metric_scopes.append((scope_sel, scope_aliases))
    if not metric_scopes:
        metric_scopes.append((statement, _scope_aliases(statement, cte_names)))

    matching_wheres: list[tuple[exp.Where, dict[str, str]]] = []
    if single is not None:
        return _single_period_reason(metric_scopes, time_col, single)
    for select_node, select_aliases in metric_scopes:
        where = select_node.args.get("where")
        if where is None or not any(
            _canonical_column(column, select_aliases) == time_col
            for column in where.find_all(exp.Column)
        ):
            return "候选 SQL 未在 WHERE 条件中使用冻结的业务时间列。"
        if not _is_bounded_time_predicate(where.this, select_aliases, time_col):
            return (
                f"候选 SQL 的时间谓词缺少完整的上下界限定：{comparison} 与 {current}。"
                + _written_dates_hint([where.this], select_aliases, time_col)
            )
        matching_wheres.append((where, select_aliases))

    if any(
        _cuts_a_month(where.this, select_aliases, time_col)
        for where, select_aliases in matching_wheres
    ):
        return (
            f"候选 SQL 的时间谓词未覆盖冻结的比较月份：{comparison} 与 {current}。"
            "起止日期要从月初 1 日开始，到月末（含）或下月 1 日（不含）为止。"
        )
    inclusive_months: set[str] = set()
    exclusive_upper_months: set[str] = set()
    for where, select_aliases in matching_wheres:
        for item in _time_column_literals(where, select_aliases, time_col):
            if not item.is_string or not re.fullmatch(
                r"20\d{2}-(?:0[1-9]|1[0-2])(?:-\d{2})?", item.this
            ):
                continue
            month = item.this[:7]
            if item.this.endswith("-01") and _is_strict_upper_bound(item):
                exclusive_upper_months.add(month)
            else:
                inclusive_months.add(month)
    expected_months = {current, comparison}
    if expected_months.issubset(inclusive_months):
        return None
    lower_month, upper_month = min(expected_months), max(expected_months)
    if lower_month in inclusive_months and _next_month(upper_month) in (
        exclusive_upper_months | inclusive_months
    ):
        return None
    return f"候选 SQL 的时间谓词未覆盖冻结的比较月份：{comparison} 与 {current}。"


# N-9 (user approved #2038): the single periods the Planner writes.
_PERIOD_MONTH = re.compile(r"(20\d{2})-(0[1-9]|1[0-2])")
_PERIOD_RANGE = re.compile(
    r"(20\d{2})-(0[1-9]|1[0-2])\s*(?:to|至|~|-)\s*(20\d{2})-(0[1-9]|1[0-2])"
)
_PERIOD_QUARTER = re.compile(
    r"(20\d{2})\s*(?:年\s*第?\s*([一二三四1-4])\s*季度|-?\s*[Qq]([1-4]))"
)
_PERIOD_HALF = re.compile(r"(20\d{2})\s*年\s*(上|下)半年")
_PERIOD_YEAR = re.compile(r"(20\d{2})\s*(?:年(?:全年|度)?)?")
_QUARTER_NUMBER = {"一": 1, "二": 2, "三": 3, "四": 4}


def _single_period_months(period: str) -> tuple[str, str] | None:
    """(first month, last month) of a single period, or None for other wording."""
    text = period.strip()
    if match := _PERIOD_RANGE.fullmatch(text):
        first = f"{match[1]}-{match[2]}"
        last = f"{match[3]}-{match[4]}"
        return (first, last) if first <= last else None
    if match := _PERIOD_MONTH.fullmatch(text):
        return f"{match[1]}-{match[2]}", f"{match[1]}-{match[2]}"
    if match := _PERIOD_QUARTER.fullmatch(text):
        raw = match[2] or match[3]
        quarter = _QUARTER_NUMBER.get(raw) or int(raw)
        return f"{match[1]}-{quarter * 3 - 2:02d}", f"{match[1]}-{quarter * 3:02d}"
    if match := _PERIOD_HALF.fullmatch(text):
        first, last = ("01", "06") if match[2] == "上" else ("07", "12")
        return f"{match[1]}-{first}", f"{match[1]}-{last}"
    if match := _PERIOD_YEAR.fullmatch(text):
        return f"{match[1]}-01", f"{match[1]}-12"
    return None


def _extract_months(
    where: exp.Where, aliases: dict[str, str], time_col: str
) -> set[str]:
    """Months named by EXTRACT(YEAR/QUARTER/MONTH FROM time_col) = number."""
    parts: dict[str, set[int]] = {"year": set(), "quarter": set(), "month": set()}
    for predicate in where.find_all(exp.EQ):
        for side, other in (
            (predicate.left, predicate.right),
            (predicate.right, predicate.left),
        ):
            if (
                isinstance(side, exp.Extract)
                and _expr_references_time_column(side, aliases, time_col)
                and isinstance(other, exp.Literal)
                and not other.is_string
                and other.this.isdigit()
            ):
                unit = side.this.name.lower()
                if unit in parts:
                    parts[unit].add(int(other.this))
    months: set[str] = set()
    for year in parts["year"]:
        if parts["month"]:
            months |= {f"{year}-{m:02d}" for m in parts["month"] if 1 <= m <= 12}
        elif parts["quarter"]:
            for q in parts["quarter"]:
                if 1 <= q <= 4:
                    months |= {f"{year}-{q * 3 - 2:02d}", f"{year}-{q * 3:02d}"}
        else:
            months |= {f"{year}-01", f"{year}-12"}
    return months


def _truncated_months(
    where: exp.Where, aliases: dict[str, str], time_col: str
) -> set[str]:
    """DATE_TRUNC('year' | 'quarter', time_col) = '2025-01-01' covers its last month."""
    months: set[str] = set()
    for predicate in where.find_all(exp.EQ):
        for side, other in (
            (predicate.left, predicate.right),
            (predicate.right, predicate.left),
        ):
            if not (
                isinstance(side, (exp.DateTrunc, exp.TimestampTrunc))
                and _expr_references_time_column(side, aliases, time_col)
            ):
                continue
            unit = str(side.args.get("unit") and side.args["unit"].name).lower()
            literal = other.find(exp.Literal)
            if literal is None or not re.fullmatch(r"20\d{2}-\d{2}-01", literal.this):
                continue
            start = date.fromisoformat(literal.this)
            span = {"year": 12, "quarter": 3}.get(unit.strip("'\""))
            if span is not None:
                last = start.month + span - 1
                months.add(f"{start.year + (last - 1) // 12}-{(last - 1) % 12 + 1:02d}")
    return months


def _scope_time_conditions(
    select: exp.Select, aliases: dict[str, str], time_col: str
) -> list[exp.Expression]:
    """WHERE and JOIN ... ON conditions of one scope that use the time column."""
    where = select.args.get("where")
    conditions = [where.this] if isinstance(where, exp.Where) else []
    conditions += [
        join.args["on"]
        for join in select.args.get("joins") or []
        if join.args.get("on")
    ]
    return [
        condition
        for condition in conditions
        if _expr_references_time_column(condition, aliases, time_col)
    ]


def _condition_months(
    condition: exp.Expression, aliases: dict[str, str], time_col: str
) -> set[str]:
    """First and last months (YYYY-MM) a time condition names; empty if unread."""
    holder = exp.Where(this=condition.copy())
    literals = _time_column_literals(holder, aliases, time_col)
    months = {
        item.this[:7]
        for item in literals
        if item.is_string
        and not _is_strict_upper_bound(item)
        and re.fullmatch(r"20\d{2}-(?:0[1-9]|1[0-2])(?:-\d{2})?", item.this)
    }
    months |= {
        _previous_month(item.this[:7])
        for item in literals
        if item.is_string
        and re.fullmatch(r"20\d{2}-(?:0[1-9]|1[0-2])-01", item.this)
        and _is_strict_upper_bound(item)
    }
    return (
        months
        | _extract_months(holder, aliases, time_col)
        | _truncated_months(holder, aliases, time_col)
    )


def _splits_out_the_period(
    select: exp.Select,
    aliases: dict[str, str],
    time_col: str,
    single: tuple[str, str],
) -> bool:
    """A wide WHERE (07-01 to 09-01) is fine when the query still separates the
    planned period: GROUP BY month, or CASE / FILTER naming exactly that period."""
    for group in select.find_all(exp.Group):
        if group.find_ancestor(exp.Select) is not select:
            continue
        for node in group.find_all(exp.DateTrunc, exp.TimestampTrunc, exp.Extract):
            unit = (
                node.args.get("unit")
                if not isinstance(node, exp.Extract)
                else node.this
            )
            if (
                unit is not None
                and unit.name.strip("'\"").lower() == "month"
                and _expr_references_time_column(node, aliases, time_col)
            ):
                return True
    for projection in select.expressions:
        for node in projection.find_all(exp.If, exp.Filter):
            condition = node.this if isinstance(node, exp.If) else node.expression
            condition = (
                condition.this if isinstance(condition, exp.Where) else condition
            )
            months = _condition_months(condition, aliases, time_col)
            if (
                months
                and (min(months), max(months)) == single
                and not _cuts_a_month(condition, aliases, time_col)
            ):
                return True
    return False


def _single_period_reason(
    metric_scopes: list[tuple[exp.Select, dict[str, str]]],
    time_col: str,
    single: tuple[str, str],
) -> str | None:
    """N-9 (user approved #2038): every metric scope keeps a time condition (in
    WHERE or JOIN ON), and at least one condition names exactly the plan's
    period, or encloses it in a query that still splits the period out (month
    on month: 7 and 8 in one WHERE, then GROUP BY month or CASE per month).
    A condition in a form not read here is let through (option A)."""
    first, last = single
    shown = first if first == last else f"{first} 至 {last}"
    scoped = [
        _scope_time_conditions(select, aliases, time_col)
        for select, aliases in metric_scopes
    ]
    # All scopes first: one scope covering the period must not excuse another
    # (prev in "cur, prev") that has no time condition at all.
    if not all(scoped):
        return "候选 SQL 未在 WHERE 条件中使用冻结的业务时间列。"
    read_any = False
    for conditions, (select, aliases) in zip(scoped, metric_scopes, strict=True):
        for condition in conditions:
            seen = _condition_months(condition, aliases, time_col)
            if not seen:
                continue
            read_any = True
            if not _is_bounded_time_predicate(
                condition, aliases, time_col
            ) or _cuts_a_month(condition, aliases, time_col):
                continue
            if (min(seen), max(seen)) == single:
                return None
            # The whole of 2025 merely surrounds an August plan; it counts only
            # when the query separates August out again.
            if (
                min(seen) <= first
                and last <= max(seen)
                and _splits_out_the_period(select, aliases, time_col, single)
            ):
                return None
    if not read_any:
        return None  # only forms not read here: let them through
    if any(
        _cuts_a_month(condition, aliases, time_col)
        for conditions, (_, aliases) in zip(scoped, metric_scopes, strict=True)
        for condition in conditions
    ):
        return (
            f"候选 SQL 的时间条件没有覆盖计划的期间：{shown}。"
            "起止日期要从月初 1 日开始，到月末（含）或下月 1 日（不含）为止。"
        )
    return f"候选 SQL 的时间条件没有覆盖计划的期间：{shown}。" + next(
        filter(
            None,
            (
                _written_dates_hint(conditions, aliases, time_col)
                for conditions, (_, aliases) in zip(scoped, metric_scopes, strict=True)
            ),
        ),
        "",
    )


def _previous_month(month: str) -> str:
    value = date.fromisoformat(f"{month}-01")
    return (
        f"{value.year - 1}-12"
        if value.month == 1
        else f"{value.year}-{value.month - 1:02d}"
    )


def _time_column_literals(
    where: exp.Where, aliases: dict[str, str], time_col: str
) -> list[exp.Literal]:
    """Literals compared with the time column; a month on any other column is bait."""
    literals: list[exp.Literal] = []
    for predicate in where.find_all(exp.Binary, exp.Between):
        if isinstance(predicate, exp.Between):
            sides = [predicate.this]
            values = [predicate.args.get("low"), predicate.args.get("high")]
        elif isinstance(predicate, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
            sides = [predicate.left, predicate.right]
            values = sides
        else:
            continue
        if not any(
            _expr_references_time_column(side, aliases, time_col) for side in sides
        ):
            continue
        for value in values:
            if value is not None:
                literals.extend(value.find_all(exp.Literal))
    return literals


def _expr_references_time_column(
    expr: exp.Expression, aliases: dict[str, str], time_col: str
) -> bool:
    return any(
        _canonical_column(col, aliases) == time_col for col in expr.find_all(exp.Column)
    )


# All that a bound on written dates is made of: no clock, INTERVAL or second column.
_WRITTEN_BOUND_NODES = (
    (exp.EQ, exp.In, exp.Between, exp.GTE, exp.GT, exp.LTE, exp.LT)
    + (exp.Column, exp.Identifier, exp.Literal, exp.Var, exp.Paren)
    + (exp.Cast, exp.DataType, exp.Date, exp.StrToDate, exp.TimeToStr)
    + (exp.DateTrunc, exp.TimestampTrunc, exp.Extract, exp.AtTimeZone)
)


def _is_written_bound(comparison: exp.Expression) -> bool:
    parts = list(comparison.walk())
    return (
        all(isinstance(part, _WRITTEN_BOUND_NODES) for part in parts)
        and sum(isinstance(part, exp.Column) for part in parts) == 1
    )


def _time_bound_flags(
    predicate: exp.Expression,
    aliases: dict[str, str],
    time_col: str,
    *,
    written: bool = False,
) -> tuple[bool, bool]:
    """Return (has_lower_bound, has_upper_bound) for time_col in a predicate tree.

    written: only dates written out count; <= CURRENT_DATE ends on another day.
    """
    node = predicate.unnest()
    if isinstance(node, exp.Not):
        return (False, False)
    if isinstance(node, exp.And):
        has_lo = False
        has_hi = False
        for part in node.flatten():
            lo, hi = _time_bound_flags(part, aliases, time_col, written=written)
            has_lo = has_lo or lo
            has_hi = has_hi or hi
        return (has_lo, has_hi)
    if isinstance(node, exp.Or):
        parts = list(node.flatten())
        if not parts:
            return (False, False)
        branch_flags = [
            _time_bound_flags(part, aliases, time_col, written=written)
            for part in parts
        ]
        return (
            all(lo for lo, _ in branch_flags),
            all(hi for _, hi in branch_flags),
        )
    if written and not _is_written_bound(node):
        return (False, False)
    if isinstance(node, (exp.EQ, exp.In, exp.Between)):
        if _expr_references_time_column(node.this, aliases, time_col):
            return (True, True)
        if isinstance(node, exp.EQ) and _expr_references_time_column(
            node.expression, aliases, time_col
        ):
            return (True, True)
        return (False, False)
    if isinstance(node, (exp.GTE, exp.GT)):
        if _expr_references_time_column(node.left, aliases, time_col):
            return (True, False)
        if _expr_references_time_column(node.right, aliases, time_col):
            return (False, True)
        return (False, False)
    if isinstance(node, (exp.LTE, exp.LT)):
        if _expr_references_time_column(node.left, aliases, time_col):
            return (False, True)
        if _expr_references_time_column(node.right, aliases, time_col):
            return (True, False)
        return (False, False)
    return (False, False)


def _is_bounded_time_predicate(
    predicate: exp.Expression, aliases: dict[str, str], time_col: str
) -> bool:
    has_lo, has_hi = _time_bound_flags(predicate, aliases, time_col, written=True)
    return has_lo and has_hi


def _written_dates_hint(
    conditions: list[exp.Expression], aliases: dict[str, str], time_col: str
) -> str:
    """What to change when the bounds are there but are not written dates."""
    if any(
        all(_time_bound_flags(condition, aliases, time_col))
        and not _is_bounded_time_predicate(condition, aliases, time_col)
        for condition in conditions
    ):
        return "起止日期请直接写明，不要用 CURRENT_DATE、INTERVAL 或其他列推算。"
    return ""


def _is_strict_upper_bound(literal: exp.Literal) -> bool:
    """True when literal sits on the exclusive upper side of `< literal` or `literal >`."""
    node: exp.Expression | None = literal
    while node is not None and not isinstance(node, exp.Where):
        parent = node.parent
        if isinstance(parent, exp.LT) and parent.right is node:
            return True
        if isinstance(parent, exp.GT) and parent.left is node:
            return True
        node = parent
    return False


_COMPARED = {exp.GTE: "from", exp.GT: "after", exp.LTE: "through", exp.LT: "before"}
_MIRRORED = {exp.GTE: exp.LTE, exp.GT: exp.LT, exp.LTE: exp.GTE, exp.LT: exp.GT}


def _bound_role(literal: exp.Literal) -> tuple[str, exp.Expression] | None:
    """How a date bounds the time column: from, after, through, before or on."""
    node: exp.Expression | None = literal
    while node is not None and not isinstance(node, exp.Where):
        parent = node.parent
        if isinstance(parent, exp.Between):
            if parent.args.get("low") is node:
                return "from", parent
            if parent.args.get("high") is node:
                return "through", parent
        if isinstance(parent, exp.EQ):
            return "on", parent
        if isinstance(parent, tuple(_COMPARED)):
            kind = type(parent) if parent.right is node else _MIRRORED[type(parent)]
            return _COMPARED[kind], parent
        node = parent
    return None


def _cuts_a_month(
    condition: exp.Expression, aliases: dict[str, str], time_col: str
) -> bool:
    """A written day that starts or ends a period inside a month (< '2025-09-15',
    >= '2025-08-10', = '2025-08-15'): the period is read month by month, so such a
    day would let a few days too many or too few pass as the whole month."""
    holder = exp.Where(this=condition.copy())
    for item in _time_column_literals(holder, aliases, time_col):
        if not item.is_string or not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", item.this):
            continue
        found = _bound_role(item)
        if found is None:
            continue
        role, comparison = found
        try:
            day = date.fromisoformat(item.this)
        except ValueError:
            return True
        last_day = (
            date(day.year + day.month // 12, day.month % 12 + 1, 1) - timedelta(days=1)
        )
        truncated = any(
            isinstance(node, (exp.DateTrunc, exp.TimestampTrunc))
            for node in comparison.walk()
        )
        if truncated:
            # DATE_TRUNC('month', d) holds whole months whatever the comparison
            # (=, <=, >, BETWEEN ...); only a month start keeps the month reading.
            aligned = day.day == 1
        elif role == "on":
            aligned = False  # one day
        elif role in ("from", "before"):
            aligned = day.day == 1
        else:  # through, after
            aligned = day == last_day
        if not aligned:
            return True
    return False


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
                name = _subject_column(column, aliases)
                pairs |= {f"{name}={value.this}" for value in values}
    return pairs


def grouping_columns(sql: str) -> set[str] | None:
    """Columns a query groups its rows by (M-1): a per-customer result and a
    total over the same filters are different subjects.  None when unparsable."""
    try:
        statement = sqlglot.parse_one(sql, read="postgres")
    except SqlglotError:
        return None
    aliases = {
        table.alias_or_name: table.name for table in statement.find_all(exp.Table)
    }
    columns: set[str] = set()
    for group in statement.find_all(exp.Group):
        select = group.find_ancestor(exp.Select)
        for item in group.expressions:
            # GROUP BY 1 names the first output column, not the number 1.
            if (
                isinstance(item, exp.Literal)
                and not item.is_string
                and item.this.isdigit()
                and select is not None
                and 1 <= int(item.this) <= len(select.expressions)
            ):
                item = select.expressions[int(item.this) - 1].unalias()
            found = {_subject_column(c, aliases) for c in item.find_all(exp.Column)}
            # Grouped by something without a column: still not the plain total.
            columns |= found or {item.sql(dialect="postgres")}
    return columns


def _subject_column(column: exp.Column, aliases: dict[str, str]) -> str:
    """The column name inside stored memory keys: changing it orphans old memories."""
    if not column.table and len(aliases) == 1:
        return f"{next(iter(aliases.values()))}.{column.name}"
    return f"{aliases.get(column.table, column.table)}.{column.name}"


def _canonical_column(column: exp.Column, aliases: dict[str, str]) -> str:
    # With one table in the query an unqualified column can only belong to it.
    if not column.table:
        inner = column.find_ancestor(exp.Select)
        if inner is not None and aliases:
            own = _own_scope_aliases(inner)
            if len(own) == 1:
                only_alias = next(iter(own))
                if only_alias in aliases:
                    return f"{aliases[only_alias]}.{column.name}"
        if len(aliases) == 1:
            return f"{next(iter(aliases.values()))}.{column.name}"
        return f".{column.name}"
    if aliases and column.table not in aliases:
        return f"().{column.name}"
    return f"{aliases.get(column.table, column.table)}.{column.name}"


def _canonical_expression(argument: exp.Expression, aliases: dict[str, str]) -> str:
    """One spelling per formula: real table names, and either order around "="."""

    def qualify(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            # As PostgreSQL resolves names: the subquery's own tables come first.
            inner = node.find_ancestor(exp.Select)
            own = _own_scope_aliases(inner) if inner is not None else {}
            scope = {**aliases, **own} if node.table or not own else own
            table, name = _canonical_column(node, scope).split(".", 1)
            return exp.column(name, table=table)
        return node

    tree = argument.unnest().copy()
    tree.parent = None
    tree = tree.transform(qualify)
    for table in tree.find_all(exp.Table):
        table.set("alias", None)
    for equality in tree.find_all(exp.EQ):
        left, right = sorted(
            (equality.this, equality.expression), key=lambda side: side.sql()
        )
        equality.set("this", left)
        equality.set("expression", right)
    return tree.sql(dialect="postgres")


def _has_required_equality(
    scope: exp.Select,
    aliases: dict[str, str],
    expected_column: str,
    expected_value: str,
) -> bool:
    """The filter must narrow every aggregated row: a top-level AND conjunct.

    It may sit in WHERE, or in the ON of a join that cannot keep unfiltered rows
    of that table (an inner join, or a LEFT-joined table itself).  Inside OR, NOT or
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
        # RIGHT / FULL joins keep every row of the joined table whatever ON says.
        if on is not None and (
            not join.side or (joined == filtered_table and join.side.upper() == "LEFT")
        ):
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


_AGGREGATE_NODES: dict[str, type[exp.Expression]] = {
    "SUM": exp.Sum,
    "COUNT": exp.Count,
    "AVG": exp.Avg,
}


def _matches_metric_argument(
    argument: exp.Expression,
    aliases: dict[str, str],
    definition: MetricDefinition,
) -> bool:
    if definition.aggregate_expressions:
        return (
            _canonical_expression(argument, aliases) in definition.aggregate_expressions
        )
    return (
        isinstance(argument, exp.Column)
        and _canonical_column(argument, aliases) == definition.aggregate_source_column
    )


def _has_disallowed_no_data_default(
    statement: exp.Select,
    cte_names: frozenset[str],
    definition: MetricDefinition,
) -> bool:
    """True when SUM/AVG masks empty or NULL values via COALESCE or CASE ELSE."""
    if definition.aggregate_function not in ("SUM", "AVG"):
        return False
    aggregate_type = _AGGREGATE_NODES[definition.aggregate_function]
    for aggregate in statement.find_all(aggregate_type):
        scope = aggregate.find_ancestor(exp.Select) or statement
        scope_aliases = _scope_aliases(scope, cte_names)
        argument = aggregate.this
        if isinstance(argument, exp.Case):
            ifs = argument.args.get("ifs") or []
            matches_any_then = any(
                isinstance(if_node, exp.If)
                and if_node.args.get("true") is not None
                and _matches_metric_argument(
                    if_node.args["true"], scope_aliases, definition
                )
                for if_node in ifs
            )
            default = argument.args.get("default")
            if matches_any_then and (
                (default is not None and not isinstance(default, exp.Null))
                or aggregate.find_ancestor(exp.Coalesce) is not None
            ):
                return True
        elif (
            definition.aggregate_function == "AVG"
            and isinstance(argument, exp.Coalesce)
            and _matches_metric_argument(argument.this, scope_aliases, definition)
        ) or (
            _matches_metric_argument(argument, scope_aliases, definition)
            and aggregate.find_ancestor(exp.Coalesce) is not None
        ):
            return True
    return False


def _is_valid_conditional_sum_case(
    argument: exp.Expression,
    aliases: dict[str, str],
    definition: MetricDefinition,
) -> bool:
    """Allow SUM(CASE WHEN <cond> THEN <metric> [ELSE NULL] END), forbidding ELSE 0."""
    if not isinstance(argument, exp.Case) or argument.this is not None:
        return False
    ifs = argument.args.get("ifs") or []
    if not ifs:
        return False
    default = argument.args.get("default")
    if default is not None and not isinstance(default, exp.Null):
        return False
    return all(
        isinstance(if_node, exp.If)
        and if_node.args.get("true") is not None
        and _matches_metric_argument(if_node.args["true"], aliases, definition)
        for if_node in ifs
    )


def _aggregate_passthrough_cte(
    aggregate: exp.Expression,
    passthrough_ctes: dict[str, _CtePkPassthrough],
) -> _CtePkPassthrough | None:
    if not passthrough_ctes or not isinstance(aggregate, exp.Count):
        return None
    argument = aggregate.this
    if _is_count_distinct(aggregate):
        argument = argument.expressions[0]
    if not isinstance(argument, exp.Column) or not argument.table:
        return None
    scope = aggregate.find_ancestor(exp.Select)
    scope_aliases = _select_table_aliases(scope) if scope is not None else {}
    if argument.table not in scope_aliases:
        return None
    cte_info = passthrough_ctes.get(scope_aliases[argument.table])
    if cte_info is not None and argument.name in cte_info.pk_columns:
        return cte_info
    return None


def _required_aggregates(
    statement: exp.Select,
    cte_names: frozenset[str],
    definition: MetricDefinition,
    *,
    passthrough_ctes: dict[str, _CtePkPassthrough] | None = None,
) -> list[exp.Expression]:
    aggregate_type = _AGGREGATE_NODES[definition.aggregate_function]
    cte_map = passthrough_ctes or {}
    found: list[exp.Expression] = []
    for aggregate in statement.find_all(aggregate_type):
        # A defaulted sum or avg would report 0 where the honest answer is "no data".
        if aggregate.find_ancestor(exp.Coalesce) is not None:
            continue
        if aggregates_outer_rows(aggregate):
            continue
        scope = aggregate.find_ancestor(exp.Select) or statement
        scope_aliases = _scope_aliases(scope, cte_names)
        argument = aggregate.this
        if _is_count_distinct(aggregate):
            argument = argument.expressions[0]
        if _matches_metric_argument(argument, scope_aliases, definition):
            found.append(aggregate)
            continue
        if definition.aggregate_function == "SUM" and _is_valid_conditional_sum_case(
            argument, scope_aliases, definition
        ):
            found.append(aggregate)
            continue
        if _aggregate_passthrough_cte(aggregate, cte_map) is not None:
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


ForeignKey = tuple[str, str, str, str]  # (child table, child column, parent, key)
Equality = tuple[str, str, str, str]  # (alias, column, alias, column) from ON


def _key_metadata(
    catalog: SnapshotCatalog | None,
) -> tuple[frozenset[ForeignKey], frozenset[tuple[str, str]]]:
    """Foreign keys and unique columns, read from the tenant's own database.

    Without a snapshot (scripts, older tests) the demo BUSINESS_JOINS stand in,
    with no unique columns: every unregistered join is then judged one-to-many.
    """
    if catalog is not None:
        return catalog.joins, catalog.unique_columns
    return (
        frozenset(
            (j.left_table, j.left_column, j.right_table, j.right_column)
            for j in BUSINESS_JOINS
        ),
        frozenset(),
    )


def _on_equalities(join: exp.Join) -> list[Equality]:
    condition = join.args.get("on")
    terms = list(condition.flatten()) if isinstance(condition, exp.And) else []
    equalities: list[Equality] = []
    for term in terms or ([condition] if condition is not None else []):
        if (
            isinstance(term, exp.EQ)
            and isinstance(term.this, exp.Column)
            and isinstance(term.expression, exp.Column)
            and term.this.table
            and term.expression.table
        ):
            equalities.append(
                (
                    term.this.table,
                    term.this.name,
                    term.expression.table,
                    term.expression.name,
                )
            )
    return equalities


def _join_equalities(scope: exp.Select) -> list[Equality]:
    """column = column pairs in the ON clauses of this SELECT's joins.

    Only top-level AND terms count: an OR or a function hides which rows match.
    """
    return [eq for join in select_joins(scope) for eq in _on_equalities(join)]


def rows_kept_once(
    start: set[str],
    aliases: dict[str, str],
    equalities: list[Equality],
    foreign_keys: frozenset[ForeignKey],
    unique_columns: frozenset[tuple[str, str]],
) -> set[str]:
    """P0-d2（补全题）：从被求和的表出发，哪些别名的关联不会复制它的行。

    输入:
      start          被求和的表在 SQL 里的别名，例如 {"e"}
      aliases        别名 → 真实表名，例如 {"e": "expense_entries", "cc": "cost_centers"}
      equalities     ON 里的等值条件，例如 [("e", "cost_center_id", "cc", "id")]
      foreign_keys   数据库外键 (孩子表, 孩子列, 父亲表, 父亲列)，
                     例如 ("expense_entries", "cost_center_id", "cost_centers", "id")
      unique_columns 每行取值唯一的 (表, 列)，例如 ("invoices", "order_id")
    输出:
      从 start 出发、每一步都不会复制行能走到的全部别名（含 start 本身）。
    一步不会复制行，只有两种情况：
      1. 从孩子走到父亲（多对一）：这一步正好是一条外键；
      2. 从父亲走到孩子，但孩子的外键列是唯一的（一对一）。
    等值条件两个方向都要试；走不到的别名由调用方当作“会复制行”。
    """

    def keeps_rows_once(
        here: str, here_column: str, there: str, there_column: str
    ) -> bool:
        here_table, there_table = aliases.get(here), aliases.get(there)
        # 1. child -> parent along a foreign key: many-to-one.
        if (here_table, here_column, there_table, there_column) in foreign_keys:
            return True
        # 2. parent -> child, but the child's key column is unique: one-to-one.
        return (
            there_table,
            there_column,
            here_table,
            here_column,
        ) in foreign_keys and (
            there_table,
            there_column,
        ) in unique_columns

    kept = set(start)
    grew = True
    while grew:  # a step can open another: o -> c first, then c -> m
        grew = False
        for left, left_column, right, right_column in equalities:
            for here, here_column, there, there_column in (
                (left, left_column, right, right_column),
                (right, right_column, left, left_column),
            ):
                if (
                    here in kept
                    and there not in kept
                    and keeps_rows_once(here, here_column, there, there_column)
                ):
                    kept.add(there)
                    grew = True
    return kept


def _repeats_own_rows(select: exp.Select) -> bool:
    """unnest() is Unnest in FROM but Explode in the SELECT list; the SQL validator
    allows no other set-returning function."""
    return select.find(exp.Unnest, exp.Explode) is not None


def _row_repeater(select: exp.Select) -> str | None:
    """What turns one row this SELECT reads into several rows of its own.

    Joins are judged apart.  A subquery that filters by unnest(...) repeats nothing.
    """
    if any(
        call.find_ancestor(exp.Select) is select
        for call in select.find_all(exp.Explode)
    ):
        return "unnest"
    group = select.args.get("group")
    if group is not None and any(
        group.args.get(kind) for kind in ("grouping_sets", "cube", "rollup")
    ):
        return "GROUPING SETS"
    return None


def _is_one_row_select(select: exp.Select | None) -> bool:
    return (
        select is not None
        and not select.args.get("group")
        and not _repeats_own_rows(select)
        and any(
            agg.find_ancestor(exp.Select) is select
            and agg.find_ancestor(exp.Window) is None
            for proj in select.expressions
            for agg in proj.find_all(exp.AggFunc)
        )
    )


def _grouped_unique_column(select: exp.Select | None) -> str | None:
    if (
        select is None
        or _repeats_own_rows(select)
        or select.args.get("distinct") is not None
    ):
        return None
    group = select.args.get("group")
    if (
        group is None
        or len(group.expressions) != 1
        or any(value for key, value in group.args.items() if key != "expressions")
    ):
        return None
    target = group.expressions[0]
    if (
        isinstance(target, exp.Literal)
        and not target.is_string
        and target.this.isdigit()
    ):
        pos = int(target.this) - 1
        return (
            select.expressions[pos].alias_or_name or None
            if 0 <= pos < len(select.expressions)
            else None
        )
    for proj in select.expressions:
        if proj.unalias() == target and proj.alias_or_name:
            return proj.alias_or_name
    return None


def _fan_out_tables(
    aggregate: exp.Expression,
    aggregate_table: str,
    catalog: SnapshotCatalog | None = None,
    *,
    passthrough_ctes: dict[str, _CtePkPassthrough] | None = None,
) -> list[str]:
    """Tables joined next to the aggregate that can repeat an aggregate_table row.

    A joined table is safe only if a chain of key steps from the aggregate's own
    table proves each of its rows meets one aggregate row (rows_kept_once).  A
    table nothing proves safe, including one the snapshot knows no key for, is
    reported: an unknown cardinality must not pass as a confirmed fact.  Tables
    inside subqueries (IN/EXISTS filters) add no rows and are not looked at.
    """
    scope = aggregate.find_ancestor(exp.Select)
    if scope is None:
        return []
    # GROUP BY unnest(...) repeats rows before they are grouped; without GROUP BY it
    # runs after the aggregate.
    if scope.args.get("group") and _row_repeater(scope) == "unnest":
        return ["unnest"]
    cte_map = passthrough_ctes or {}
    counted = _aggregate_passthrough_cte(aggregate, cte_map)
    if counted is not None and (repeater := _row_repeater(counted.select)):
        return [repeater]
    cte_map = {
        name: cte for name, cte in cte_map.items() if not _row_repeater(cte.select)
    }
    tree = _select_relation_tree(scope)
    if tree is None or isinstance(tree, _SourceLeaf):
        return []
    leaves = _relation_leaves(tree)
    alias_counts = Counter(leaf.alias for leaf in leaves if leaf.alias)
    cte_alias_info: dict[str, _CtePkPassthrough] = {}
    resolved_aliases: dict[str, str] = {}
    display_names: dict[str, str] = {}
    slot_by_index: dict[int, str] = {}
    one_row_slots: set[str] = set()
    extra_unique: set[tuple[str, str]] = set()
    for leaf in leaves:
        unambiguous = bool(leaf.alias and alias_counts[leaf.alias] == 1)
        slot = leaf.alias if unambiguous else f"#{leaf.index}"
        slot_by_index[leaf.index] = slot
        display_names[slot] = leaf.name
        if (
            unambiguous
            and leaf.is_table
            and leaf.name in cte_map
            and cte_map[leaf.name].base_table == aggregate_table
        ):
            resolved_aliases[slot] = aggregate_table
            cte_alias_info[slot] = cte_map[leaf.name]
        elif leaf.is_table:
            resolved_aliases[slot] = leaf.name
        else:
            table_token = f"({leaf.alias or leaf.name})"
            resolved_aliases[slot] = table_token
            if unambiguous:
                if _is_one_row_select(leaf.subquery):
                    one_row_slots.add(slot)
                if ucol := _grouped_unique_column(leaf.subquery):
                    extra_unique.add((table_token, ucol))

    if aggregate_table not in resolved_aliases.values():
        # The aggregate reads a CTE or derived table; lineage checks judge those.
        return []
    candidates = [
        slot
        for slot, table in resolved_aliases.items()
        if table == aggregate_table and not slot.startswith("#")
    ]
    if len(candidates) <= 1:
        start = set(candidates)
    else:
        referenced = {
            col.table for col in aggregate.find_all(exp.Column) if col.table
        } & set(candidates)
        start = referenced if len(referenced) == 1 else {candidates[0]}

    base_fks, base_unique = _key_metadata(catalog)
    unique_columns = base_unique | frozenset(extra_unique)

    def valid_cte_eq(eq: Equality) -> bool:
        return (
            eq[0] not in cte_alias_info
            or eq[1] in cte_alias_info[eq[0]].verbatim_columns
        ) and (
            eq[2] not in cte_alias_info
            or eq[3] in cte_alias_info[eq[2]].verbatim_columns
        )

    steps_by_id: dict[int, list[_StepInfo]] = {}

    def collect_slots(node: _RelationNode) -> frozenset[str]:
        if isinstance(node, _SourceLeaf):
            steps_by_id[id(node)] = []
            return frozenset({slot_by_index[node.index]})
        left_slots = collect_slots(node.left)
        right_slots = collect_slots(node.right)
        side = (node.join.side or "").upper()
        step_eqs = [
            eq
            for eq in _on_equalities(node.join)
            if valid_cte_eq(eq)
            and {eq[0], eq[2]} <= (left_slots | right_slots)
            and not (side in ("LEFT", "FULL") and {eq[0], eq[2]} <= left_slots)
            and not (side in ("RIGHT", "FULL") and {eq[0], eq[2]} <= right_slots)
        ]
        info = _StepInfo(node, left_slots, right_slots, side, step_eqs)
        steps_by_id[id(node)] = [
            *steps_by_id[id(node.left)],
            *steps_by_id[id(node.right)],
            info,
        ]
        return left_slots | right_slots

    all_slots = collect_slots(tree)
    steps = steps_by_id[id(tree)]
    all_eqs = [eq for step in steps for eq in step.eqs]
    derived_fks: set[ForeignKey] = set()
    for a1, c1, a2, c2 in all_eqs:
        t1, t2 = resolved_aliases.get(a1, ""), resolved_aliases.get(a2, "")
        if (t1, c1) in extra_unique and t2:
            derived_fks.add((t2, c2, t1, c1))
        if (t2, c2) in extra_unique and t1:
            derived_fks.add((t1, c1, t2, c2))
    foreign_keys = base_fks | frozenset(derived_fks)

    def step_is_forced(step: _StepInfo, non_null: set[str]) -> bool:
        if step.side == "LEFT":
            return bool(step.right_slots & non_null)
        if step.side == "RIGHT":
            return bool(step.left_slots & non_null)
        if step.side == "FULL":
            return bool(step.left_slots & non_null) and bool(
                step.right_slots & non_null
            )
        return bool((step.left_slots | step.right_slots) & non_null)

    def expand_one_row(reached: set[str], *, active_steps: list[_StepInfo]) -> set[str]:
        kept_set = set(reached)
        grew = True
        while grew:
            grew = False
            for step in active_steps:
                if (
                    step.right_slots <= one_row_slots
                    and step.side in ("", "LEFT")
                    and (step.left_slots & kept_set)
                    and not (step.right_slots <= kept_set)
                ):
                    kept_set |= step.right_slots
                    grew = True
                if (
                    step.left_slots <= one_row_slots
                    and step.side in ("", "RIGHT")
                    and (step.right_slots & kept_set)
                    and not (step.left_slots <= kept_set)
                ):
                    kept_set |= step.left_slots
                    grew = True
        return kept_set

    unsafe: set[str] = set()
    visited_checks: set[tuple[int, frozenset[str]]] = set()

    def check_preserved(sub: _RelationNode, entry: set[str]) -> None:
        key = (id(sub), frozenset(entry))
        if not entry or isinstance(sub, _SourceLeaf) or key in visited_checks:
            return
        visited_checks.add(key)
        sub_steps = steps_by_id[id(sub)]
        non_null = set(entry)
        changed = True
        while changed:
            changed = False
            for step in sub_steps:
                if not step_is_forced(step, non_null):
                    continue
                for left_alias, _, right_alias, _ in step.eqs:
                    for alias in (left_alias, right_alias):
                        if alias not in non_null:
                            non_null.add(alias)
                            changed = True

        forced_steps = [step for step in sub_steps if step_is_forced(step, non_null)]
        forced_ids = {id(step) for step in forced_steps}
        forced_kept: set[str] = set()
        grown = set(entry)
        while grown != forced_kept:
            forced_kept = grown
            # An outer join that may stay empty still adds at most one row per key, but
            # its ON may be used only once every table on its preserved side is proven:
            # it removes no repeated row there.  FULL joins are left out on purpose.
            usable = [
                step
                for step in sub_steps
                if id(step) in forced_ids
                or not step.side
                or (step.side == "LEFT" and step.left_slots <= forced_kept)
                or (step.side == "RIGHT" and step.right_slots <= forced_kept)
            ]
            grown = expand_one_row(
                rows_kept_once(
                    forced_kept,
                    resolved_aliases,
                    [eq for step in usable for eq in step.eqs],
                    foreign_keys,
                    unique_columns,
                ),
                active_steps=usable,
            )
        for step in sub_steps:
            if (
                step.side in ("LEFT", "FULL")
                and (step.left_slots & non_null)
                and not (step.right_slots & non_null)
            ):
                unsafe.update(step.left_slots - forced_kept)
                step_kept = rows_kept_once(
                    forced_kept & step.left_slots,
                    resolved_aliases,
                    step.eqs,
                    foreign_keys,
                    unique_columns,
                )
                check_preserved(step.node.right, step_kept & step.right_slots)
            if (
                step.side in ("RIGHT", "FULL")
                and (step.right_slots & non_null)
                and not (step.left_slots & non_null)
            ):
                unsafe.update(step.right_slots - forced_kept)
                step_kept = rows_kept_once(
                    forced_kept & step.right_slots,
                    resolved_aliases,
                    step.eqs,
                    foreign_keys,
                    unique_columns,
                )
                check_preserved(step.node.left, step_kept & step.left_slots)

    check_preserved(tree, start)

    kept = (
        expand_one_row(
            rows_kept_once(
                start, resolved_aliases, all_eqs, foreign_keys, unique_columns
            ),
            active_steps=steps,
        )
        - unsafe
    )
    return sorted({display_names[slot] for slot in all_slots if slot not in kept})
