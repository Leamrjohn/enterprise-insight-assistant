"""Read-only SQL validation with a tenant snapshot table boundary."""

import sqlglot
from app.modules.analysis.catalog.semantic_catalog import is_allowed_table
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from sqlglot import exp
from sqlglot.errors import ParseError


def validate_sql(
    sql: str,
    allowed_tables: set[str],
    *,
    catalog: SnapshotCatalog | None = None,
) -> None:
    """Accept one read-only query and keep every physical table in scope.

    CTEs, subqueries, wildcard projection and flexible joins are deliberately
    allowed.  The security invariant is instead that every physical table
    belongs to the current company's frozen schema snapshot.
    """
    statement = _parse_single_select(sql)
    _validate_no_side_effects(statement)
    _validate_cte_names(statement, allowed_tables, catalog)
    _validate_tables(statement, allowed_tables, catalog)


def _parse_single_select(sql: str) -> exp.Select:
    try:
        statements = sqlglot.parse(sql, read="postgres")
    except ParseError as error:
        raise ValueError(f"SQL语法错误: {error}") from error

    if not statements:
        raise ValueError("SQL不能为空")

    if len(statements) != 1:
        raise ValueError("不允许执行多条SQL语句")

    statement = statements[0]
    if not isinstance(statement, exp.Select):
        # The caller supplied SQL text; its statement kind violates the value contract.
        raise ValueError("仅允许SELECT语句")  # noqa: TRY004

    return statement


# A top-level SELECT can still carry writes (data-modifying CTEs, SELECT INTO),
# row locks, or server-side functions with side effects.  The read-only role
# and transaction would stop most of them; this layer must not rely on that.
_WRITE_NODE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Merge",
    "Create",
    "Drop",
    "Alter",
    "AlterTable",
    "Command",
    "Into",
)
_WRITE_NODES = tuple(
    getattr(exp, name) for name in _WRITE_NODE_NAMES if hasattr(exp, name)
)
_DENIED_FUNCTION_PREFIXES = ("pg_", "lo_", "dblink", "txid_")
_DENIED_FUNCTIONS = frozenset(
    {
        "set_config",
        "current_setting",
        "query_to_xml",
        "query_to_xml_and_xmlschema",
        "table_to_xml",
        "cursor_to_xml",
        # Grow one value to gigabytes in memory before statement_timeout fires.
        "repeat",
        "pad",  # sqlglot parses lpad and rpad as one Pad node
    }
)


# sqlglot 认识但只会泄露服务器信息的函数节点（version()、current_user 等）
_DENIED_FUNCTION_NODES = tuple(
    getattr(exp, name)
    for name in (
        "CurrentUser",
        "SessionUser",
        "CurrentDatabase",
        "CurrentSchema",
        "CurrentVersion",
    )
    if hasattr(exp, name)
)
# sqlglot 不认识、但已确认对只读分析安全的函数名（小写）。目前为空。
_ALLOWED_UNKNOWN_FUNCTIONS: frozenset[str] = frozenset()


def _function_names(node: exp.Func) -> set[str]:
    names = {node.sql_name().lower()}
    if isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc)):
        names.add(str(node.name).lower())
    return names


def _denied_function_name(node: exp.Func) -> str | None:
    """返回要拒绝的函数名；允许则返回 None。

    黑名单只能拦已知的坏函数；PostgreSQL 内置函数太多（如 database_to_xml
    不点名任何表就能导出整库），所以 sqlglot 不认识的函数默认拒绝。
    """
    for name in _function_names(node):
        if name in _DENIED_FUNCTIONS or name.startswith(_DENIED_FUNCTION_PREFIXES):
            return name
    if isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc)):
        name = str(node.name).lower()
        if name not in _ALLOWED_UNKNOWN_FUNCTIONS:
            return name
    if isinstance(node, _DENIED_FUNCTION_NODES):
        return node.sql_name().lower()
    return None


def _validate_no_side_effects(statement: exp.Select) -> None:
    # ValueError is this module's rejection contract for unsafe SQL text.
    for node in statement.walk():
        if isinstance(node, _WRITE_NODES):
            raise ValueError("查询中不允许包含写入或结构修改语句")  # noqa: TRY004
        if isinstance(node, exp.Lock):
            raise ValueError("查询中不允许加锁（FOR UPDATE / FOR SHARE）")  # noqa: TRY004
        if isinstance(node, exp.Func):
            denied = _denied_function_name(node)
            if denied is not None:
                raise ValueError(f"函数 {denied} 不允许在业务查询中使用")


def _folded(identifier: exp.Expression | None) -> str:
    """The name PostgreSQL resolves: unquoted identifiers are lower case."""
    if not isinstance(identifier, exp.Identifier):
        return ""
    return identifier.name if identifier.args.get("quoted") else identifier.name.lower()


def _cte_name(cte: exp.Expression) -> str:
    return _folded(cte.args["alias"].this)


def _visible_cte_names(table: exp.Table) -> set[str]:
    """CTE names this table can refer to: only those of the queries around it.

    A CTE inside a subquery must not hide a real table of the same name outside
    it, and inside a WITH only the CTEs written earlier exist: PostgreSQL reads a
    CTE's own name, or a later one, as the real table.
    """
    names: set[str] = set()
    child: exp.Expression = table
    node = table.parent
    while node is not None:
        if isinstance(node, exp.With):
            names.update(_cte_name(cte) for cte in node.expressions[: child.index])
        with_ = node.args.get("with_")
        if isinstance(with_, exp.With) and with_ is not child:
            names.update(_cte_name(cte) for cte in with_.expressions)
        child, node = node, node.parent
    return names


def _validate_cte_names(
    statement: exp.Select, allowed_tables: set[str], catalog: SnapshotCatalog | None
) -> None:
    """A CTE may not pass itself off as a business or system table."""
    for with_ in statement.find_all(exp.With):
        if with_.args.get("recursive"):
            raise ValueError("不允许使用递归查询（WITH RECURSIVE）")
        for cte in with_.expressions:
            name = cte.alias_or_name.lower()
            if (
                name.startswith("pg_")
                or name in allowed_tables
                or (catalog is not None and catalog.has_table(name))
            ):
                raise ValueError(f"临时结果名 {name!r} 不能与数据表或系统表同名")


def _validate_tables(
    statement: exp.Select,
    allowed_tables: set[str],
    catalog: SnapshotCatalog | None,
) -> None:
    """Treat CTE names as local aliases; validate every physical table."""
    physical_table_count = 0

    for table_node in statement.find_all(exp.Table):
        if table_node.db or table_node.catalog:
            raise ValueError("不允许指定数据库或Schema")

        table_name = table_node.name
        if _folded(table_node.this) in _visible_cte_names(table_node):
            continue

        physical_table_count += 1
        if catalog is None and not is_allowed_table(table_name):
            raise ValueError(f"表 {table_name!r} 不在业务目录中")

        if catalog is not None and not catalog.has_table(table_name):
            raise ValueError(f"表 {table_name!r} 不在当前公司数据目录中")

        if table_name not in allowed_tables:
            raise ValueError(f"表 {table_name!r} 不在当前工具白名单中")

    if not physical_table_count:
        raise ValueError("查询必须包含业务数据表")
