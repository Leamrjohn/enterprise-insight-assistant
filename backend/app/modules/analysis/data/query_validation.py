"""Deterministic post-execution evidence checks for controlled SQL."""

from __future__ import annotations

import sqlglot
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import (
    QueryContract,
    QueryResultAssessment,
)
from sqlglot import exp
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
    # Reading LATERAL comes second: it may only add rejections, never lift one.
    read = _read_measures(sql, len(columns)) or _read_measures(
        sql, len(columns), open_laterals=True
    )
    if read is None:
        return None
    statement, scope, measures = read
    if any(row[index] is not None for row in rows for index in measures):
        return None
    if (
        len(rows) == 1
        and not non_finite  # a stored NaN is a record
        and _proves_no_records(statement, scope, catalog)
    ):
        return QueryResultAssessment(
            status="no_matching_records",
            reason="在当前筛选范围内未找到可聚合的匹配记录。",
        )
    return _unproven()


def _read_measures(
    sql: str, width: int, *, open_laterals: bool = False
) -> tuple[exp.Query, Scope, list[int]] | None:
    """The query and the positions of its measures; None when it shows none."""
    try:
        statement = sqlglot.parse_one(sql, read="postgres")
        if open_laterals and not _open_laterals(statement):
            return None
        statement = qualify(
            statement,
            dialect="postgres",
            validate_qualify_columns=False,
            quote_identifiers=False,
        )
    except SqlglotError:
        return None
    scope = build_scope(statement)
    if not isinstance(statement, exp.Query) or scope is None:
        return None
    if len(statement.selects) != width:
        return None
    if open_laterals:
        _show_outer_sources(scope)
    measures = [
        index
        for index, output in enumerate(statement.selects)
        if _is_measure(output, scope)
    ]
    return (statement, scope, measures) if measures else None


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


def _show_outer_sources(scope: Scope) -> None:
    """Let each inner query read the FROM items to its left and those further out.

    Only to its left: two items that read each other would never end.
    shortcut: sqlglot lists a parenthesised JOIN last, so a LATERAL after one misses its
    totals and stays evidence as before; order by position in the text if that matters.
    """
    for inner in reversed(list(scope.traverse())):  # outer queries first
        outer: dict = {}
        for name, source in inner.parent.sources.items() if inner.parent else ():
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
