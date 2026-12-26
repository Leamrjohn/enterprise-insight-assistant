"""Deterministic post-execution evidence checks for controlled SQL."""

from __future__ import annotations

import sqlglot
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import (
    QueryContract,
    QueryResultAssessment,
)
from sqlglot import ErrorLevel, exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope


def missing_columns(
    contract: QueryContract | None, columns: list[object] | None
) -> list[str]:
    """Agreed columns a result lacks; none when it has no columns to compare."""
    if contract is None or not columns:
        return []
    returned = {str(column) for column in columns}
    return [name for name in contract.expected_columns if name not in returned]


def assess_query_result(
    *,
    sql: str,
    columns: list[object] | None,
    rows: list[object] | None,
    contract: QueryContract | None,
    catalog: SnapshotCatalog | None = None,
    non_finite: bool = False,
) -> QueryResultAssessment:
    """Classify evidence quality; a database success alone is not an answer.

    ``non_finite``: the executor turned a NaN or infinity into NULL.
    """
    normalized_columns = [str(column) for column in (columns or [])]
    normalized_rows = list(rows or [])
    if not normalized_columns:
        return QueryResultAssessment(
            status="invalid_result_shape",
            reason="查询未返回可识别的结果列。",
        )
    if not normalized_rows:
        return QueryResultAssessment(
            status="no_matching_records",
            reason="在当前筛选范围内未找到匹配记录。",
        )
    if any(
        not isinstance(row, (list, tuple)) or len(row) != len(normalized_columns)
        for row in normalized_rows
    ):
        return QueryResultAssessment(
            status="invalid_result_shape",
            reason="查询结果的列数与记录内容不一致。",
        )
    if missing := missing_columns(contract, columns):
        return QueryResultAssessment(
            status="invalid_result_shape",
            reason=(
                f"查询未返回约定的业务结果列：{'、'.join(missing)}；"
                f"实际返回的列：{'、'.join(normalized_columns)}"
            ),
        )
    empty = _empty_measures(
        sql, normalized_columns, normalized_rows, catalog, non_finite=non_finite
    )
    if empty is not None:
        return empty
    first_row = normalized_rows[0]
    assert isinstance(first_row, (list, tuple))
    if (
        contract is not None
        and contract.result_kind == "aggregate"
        and len(normalized_rows) == 1
        and all(value is None for value in first_row)
    ):
        # #270: no measure was found in the SQL, but a blank total is still no evidence.
        return _unproven()
    return QueryResultAssessment(status="supported", reason="查询结果满足证据契约。")


def _unproven() -> QueryResultAssessment:
    """Not "no records": DESC puts NULL first, so a top 5 may hide the real values;
    a growth rate is NULL without a previous period; a nullable column may be blank.
    """
    return QueryResultAssessment(
        status="invalid_result_shape",
        reason=(
            "查询结果的指标列全部为空，不能作为证据，也不能据此确认没有记录。"
            "要确认有没有记录，请同时返回 COUNT(*)；取排名时请用 NULLS LAST；"
            "要列出没有记录的对象，请改用 COUNT 或只列名称。"
        ),
    )


def _empty_measures(
    sql: str,
    columns: list[str],
    rows: list,
    catalog: SnapshotCatalog | None,
    *,
    non_finite: bool,
) -> QueryResultAssessment | None:
    """W2-1: ('华东', None) names a group but measures nothing, so it is no evidence.

    None when any measure has a value, or the SQL shows no measure at all.
    """
    if None not in rows[0]:
        return None
    # Later readings may only add rejections, never lift one: each is used only when
    # those before it found no measure.
    read = _read_measures(sql, columns) or _read_measures(
        sql, columns, open_laterals=True
    )
    provable = read is not None
    read = read or _read_measures(sql, columns, open_laterals=True, spell_out=True)
    if read is None:
        return None
    statement, scope, measures = read
    if any(row[index] is not None for row in rows for index in measures):
        return None
    if (
        provable
        and len(rows) == 1
        and not non_finite  # a stored NaN is a record
        and _proves_no_records(statement, scope, catalog)
    ):
        return QueryResultAssessment(
            status="no_matching_records",
            reason="在当前筛选范围内未找到可聚合的匹配记录。",
        )
    return _unproven()


def _read_measures(
    sql: str,
    columns: list[str],
    *,
    open_laterals: bool = False,
    spell_out: bool = False,
) -> tuple[exp.Query, Scope, list[int]] | None:
    """The query and the positions of its measures; None when it shows none.

    ``spell_out`` (#387): first write out what the SQL leaves to PostgreSQL.
    """
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
        if not isinstance(parsed, exp.Query):
            return None
        if open_laterals and not _open_laterals(parsed) and not spell_out:
            return None
        # qualify() rewrites USING, so look for it first.
        merges = any(
            join.args.get("using") or join.method == "NATURAL"
            for join in parsed.find_all(exp.Join)
        )
        ordered = None if spell_out else _order_stars(parsed)
        if ordered is not None and not open_laterals and _open_laterals(ordered):
            return None  # * covers totals that only the next reading can see
        if spell_out:
            _name_outputs(parsed)
        statement = qualify(
            parsed if ordered is None else ordered,
            dialect="postgres",
            expand_stars=not spell_out,  # it cannot when a real table is covered
            validate_qualify_columns=False,
            quote_identifiers=False,
        )
        scope = build_scope(statement)
        if not isinstance(statement, exp.Query) or scope is None:
            return None
        order: dict[int, int] = {}
        stars: list[int] = []
        if spell_out:
            order = {id(node): i for i, node in enumerate(statement.walk(bfs=False))}
            if not _spell_out_stars(scope, order, merges=merges):
                return None
            stars = [i for i, node in enumerate(statement.selects) if node.is_star]
        if len(statement.selects) != len(columns) and not stars:
            return None
        if ordered is not None and any(node.is_star for node in statement.selects):
            return None  # a real table: only spell_out can place what follows
        if open_laterals:
            _show_outer_sources(scope, order)
        if spell_out:
            _find_bare_names(scope)
    except SqlglotError:
        return None
    measures = [
        index
        for index, output in enumerate(statement.selects)
        if _is_measure(output, scope)
    ]
    if stars:
        # Outputs before the first * left and after the last one keep their place.  How
        # many columns those between return is unknown here, but the result names them.
        shift = len(columns) - len(statement.selects)
        end = stars[-1] + 1 + shift
        names = {
            statement.selects[index].output_name
            for index in measures
            if stars[0] <= index < end - shift
        }
        if not names <= set(columns[stars[0] : end]):
            return None
        measures = [
            *(index for index in measures if index < stars[0]),
            *(i for i in range(stars[0], end) if columns[i] in names),
            *(index + shift for index in measures if index >= end - shift),
        ]
    return (statement, scope, measures) if measures else None


def _order_stars(statement: exp.Expression) -> exp.Expression | None:
    """#398: sqlglot expands * into tables and CTEs first, then subqueries; PostgreSQL
    follows the text and puts the columns merged by USING first.  Written as l.*, w.*
    the order is given and sqlglot still finds the columns.  None: read it as it is.
    """
    statement = statement.copy()
    rewritten = False
    for select in list(statement.find_all(exp.Select)):
        if not select.args.get("from_") or not any(
            isinstance(output, exp.Star) for output in select.expressions
        ):
            continue
        sources, joins = _from_items(select)
        merges = any(join.args.get("using") for join in joins)
        if len(sources) == 1:
            continue
        if merges and (
            joins != select.args.get("joins")
            or any(set(join.args) <= {"this"} for join in joins)
        ):
            # shortcut: sqlglot looks for a USING column across commas and parentheses,
            # PostgreSQL does not; the whole query is read as before until that matters.
            return None
        stars = [exp.Column(this=exp.Star(), table=name) for name in sources]
        merged: list[exp.Identifier] = []
        for place, join in enumerate(joins, start=2):
            using = join.args.get("using") or []
            for star in stars[:place]:
                for column in using:
                    star.this.append("except_", column.copy())
            merged = [*using, *(column for column in merged if column not in using)]
        outputs: list[exp.Expression] = []
        for output in select.expressions:
            if isinstance(output, exp.Star):
                outputs += [exp.Column(this=column.copy()) for column in merged]
                outputs += [star.copy() for star in stars]
            else:
                outputs.append(output)
        select.set("expressions", outputs)
        rewritten = True
    return statement if rewritten else None


def _from_items(item: exp.Expression) -> tuple[list[exp.Identifier], list[exp.Join]]:
    """The names of the FROM items in the order of the text, and the joins between."""
    inner = item.args["from_"].this if isinstance(item, exp.Select) else item.this
    if isinstance(item, exp.Select) or (
        isinstance(item, exp.Subquery) and isinstance(inner, exp.Table | exp.Subquery)
    ):
        names, joins = _from_items(inner)
    else:
        alias = item.args.get("alias")
        name = alias.this if alias else inner
        if not isinstance(name, exp.Identifier):  # PostgreSQL 16 needs no alias
            name = exp.to_identifier(f"_from_{id(item)}")
            item.set("alias", exp.TableAlias(this=name))
        names, joins = [name.copy()], []
    for join in item.args.get("joins") or []:
        more, inside = _from_items(join.this)
        names += more
        joins += [join, *inside]
    return names, joins


def _name_outputs(statement: exp.Expression) -> None:
    """Give SUM(x) without AS the name PostgreSQL does: sum."""
    for select in statement.find_all(exp.Select):
        for output in select.selects:
            if not output.output_name:
                name = _default_name(output)
                output.replace(exp.alias_(output.copy(), name, quoted=True))


def _default_name(node: exp.Expression) -> str:
    """shortcut: ceiling() and variance() are printed under another name, so they stay
    unnoticed as before; keep the original function names if that matters.
    """
    while isinstance(node, exp.Paren | exp.Cast | exp.Subquery):
        node = node.this
    if isinstance(node, exp.Query):
        first = node.selects[0]
        return first.output_name or _default_name(first)
    if isinstance(node, exp.Case):
        return "case"
    text = node.sql("postgres", unsupported_level=ErrorLevel.IGNORE)
    name = text.partition("(")[0].lower()
    called = isinstance(node, exp.Func | exp.Window | exp.Filter | exp.WithinGroup)
    return name if called and name.isidentifier() else "?column?"


def _spell_out_stars(scope: Scope, order: dict[int, int], *, merges: bool) -> bool:
    """Replace each * by the columns it covers, in the order of the text as PostgreSQL
    does.  Those of a real table are unknown here: t.* stands for them, and they measure
    nothing.  ``merges``: USING moves columns to the front, so no place is certain.
    False if a UNION keeps a *: its branches are matched by position.
    """
    for inner in scope.traverse():  # inner queries first
        if not isinstance(inner.expression, exp.Select):
            continue
        sources = sorted(
            inner.selected_sources.items(), key=lambda item: order[id(item[1][0])]
        )
        outputs: list[exp.Expression] = []
        for output in inner.expression.selects:
            if not output.is_star:
                outputs.append(output)
                continue
            covered: list[exp.Expression] = []
            for name, (_, source) in sources:
                if isinstance(output, exp.Column) and output.table != name:
                    continue
                known = isinstance(source, Scope) and isinstance(
                    source.expression, exp.Query
                )
                covered += [
                    exp.column(exp.Star() if column == "*" else column, table=name)
                    for column in (source.expression.named_selects if known else "*")
                ]
            unplaced = [exp.Star()] if merges else []
            outputs += [*unplaced, *covered, *unplaced]
        if inner.is_union and any(output.is_star for output in outputs):
            return False
        inner.expression.set("expressions", outputs)
    return True


def _find_bare_names(scope: Scope) -> None:
    """Point a bare s at the nearest subquery that returns s.

    Stops at a real table on the way: it may have an s of its own.
    """
    for inner in scope.traverse():
        for column in inner.columns:
            level: Scope | None = inner
            while level and not column.table:
                hidden = False
                for name, (_, source) in level.selected_sources.items():
                    if not isinstance(source, Scope):
                        hidden = True
                    elif column.name in source.expression.named_selects:
                        column.set("table", exp.to_identifier(name))
                level = None if hidden else level.parent


def _open_laterals(statement: exp.Expression) -> bool:
    """#273: sqlglot hides what a LATERAL (SELECT …) returns, but knows it for a plain
    subquery.  LATERAL only changes what the subquery may read, not what it returns.
    """
    laterals = [
        node
        for node in statement.find_all(exp.Lateral)
        if isinstance(node.this, exp.Subquery)
    ]
    for lateral in laterals:
        subquery = lateral.this
        subquery.set("alias", lateral.args.get("alias"))
        lateral.replace(subquery)
    return bool(laterals)


def _show_outer_sources(scope: Scope, order: dict[int, int]) -> None:
    """Let each inner query read the FROM items to its left and those further out.

    Only to its left: two items that read each other would never end.
    ``order``: where each node stands in the text; sqlglot lists a parenthesised JOIN
    last, wherever it stands.  Empty: keep that.
    """
    for inner in reversed(list(scope.traverse())):  # outer queries first
        if inner.parent is None:
            continue
        place = {
            name: order.get(id(node), -1) for name, node in inner.parent.references
        }
        outer: dict = {}
        for name, source in sorted(
            inner.parent.sources.items(),
            key=lambda item: place.get(item[0], -1),  # those further out come first
        ):
            if source is inner:
                break
            if name not in inner.sources:
                outer[name] = source
        inner.sources = outer | inner.sources


# These count or order the result's own rows: a value here measures no business data.
_ROW_POSITION = (
    exp.RowNumber,
    exp.Rank,
    exp.DenseRank,
    exp.PercentRank,
    exp.CumeDist,
    exp.Ntile,
)


def _unwrapped(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Alias | exp.Paren | exp.Cast | exp.Round):
        node = node.this
    return node


def _is_measure(output: exp.Expression, scope: Scope) -> bool:
    """The column comes from an aggregate, here or in a query it reads."""
    node = _unwrapped(output)
    if isinstance(node, exp.Window) and isinstance(
        node.this, (*_ROW_POSITION, exp.Count)
    ):
        return False
    if output.find(exp.AggFunc) is not None:
        return True
    for column in output.find_all(exp.Column):
        source = scope.sources.get(column.table)
        if isinstance(source, Scope):
            names = source.expression.named_selects
            if column.name in names and _measured_at(source, names.index(column.name)):
                return True
    nodes = {id(node) for node in output.walk()}
    return any(
        id(inner.expression) in nodes and _measured_at(inner, 0)
        for inner in scope.subquery_scopes
    )


def _measured_at(scope: Scope, index: int) -> bool:
    if scope.union_scopes:
        return any(_measured_at(branch, index) for branch in scope.union_scopes)
    outputs = scope.expression.selects
    return index < len(outputs) and _is_measure(outputs[index], scope)


def _proves_no_records(
    statement: exp.Query, scope: Scope, catalog: SnapshotCatalog | None
) -> bool:
    """Only constants beside plain aggregates of one table's NOT NULL columns, without
    GROUP BY: such an aggregate is NULL only when no row was aggregated.  Totals of two
    joined tables are not: orders without invoices would leave both empty.
    """
    if catalog is None or statement.args.get("group"):
        return False
    if not all(isinstance(source, exp.Table) for source in scope.sources.values()):
        return False
    measured = set()
    for output in statement.selects:
        node = _unwrapped(output)
        if isinstance(node, exp.Sum | exp.Avg | exp.Min | exp.Max):
            column = node.this
            table = (
                scope.sources.get(column.table)
                if isinstance(column, exp.Column)
                else None
            )
            if (
                table is None
                or (table.name, column.name) not in catalog.not_null_columns
            ):
                return False
            measured.add(column.table)
        elif output.find(exp.Column, exp.AggFunc, exp.Query) is not None:
            return False
    return len(measured) == 1
