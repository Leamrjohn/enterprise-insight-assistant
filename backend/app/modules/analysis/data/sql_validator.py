"""Read-only SQL validation with a tenant snapshot table boundary."""

import sqlglot
from app.modules.analysis.catalog.semantic_catalog import is_allowed_table
from app.modules.analysis.catalog.snapshot_catalog import (
    CREDENTIAL_COLUMN,
    SnapshotCatalog,
)
from sqlglot import TokenType, exp
from sqlglot.errors import OptimizeError, ParseError, TokenError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope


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
    _validate_no_server_keywords(sql)
    _validate_no_side_effects(statement)
    _validate_no_ambiguous_syntax(statement)
    _validate_cast_types(statement)
    _validate_no_credentials(statement)
    _validate_cte_names(statement, allowed_tables, catalog)
    _validate_tables(statement, allowed_tables, catalog)
    if catalog is not None:
        # After _validate_tables: every starred table is a known catalog table.
        _validate_no_starred_credentials(statement, catalog)
        _validate_registered_columns(statement, catalog)
    _validate_joins_have_conditions(statement)


def validate_registered_columns(sql: str, catalog: SnapshotCatalog) -> None:
    """N-13 alone, for repository SQL whose other rules are fixed in code."""
    _validate_registered_columns(_parse_single_select(sql), catalog)


def _validate_registered_columns(
    statement: exp.Select, catalog: SnapshotCatalog
) -> None:
    """N-13: every column read from a physical table must be one left open.

    sqlglot resolves each name the way PostgreSQL does, innermost scope first,
    and expands stars, so an open customers.phone cannot cover users.phone
    inside an EXISTS (#2107).  It needs the hidden columns to do that.
    """
    if not catalog.hidden_columns:
        return
    schema: dict[str, dict[str, str]] = {}
    for table, columns in (*catalog.tables.items(), *catalog.hidden_columns.items()):
        schema.setdefault(table, {}).update(dict.fromkeys(columns, "unknown"))
    hidden_names = {c.lower() for cols in catalog.hidden_columns.values() for c in cols}
    try:
        resolved = qualify(
            statement.copy(),
            schema=schema,
            dialect="postgres",
            validate_qualify_columns=False,
            quote_identifiers=False,
        )
    except OptimizeError as error:
        # e.g. t.x where table t has no column x: PostgreSQL would refuse it too.
        raise ValueError(f"查询引用了数据目录中不存在的列：{error}") from error
    # codex #2137: a bare alias (u, u::text, (u).*, (u).salary) is the whole row,
    # closed columns included; qualify turns it into a TableColumn, out of scope.columns.
    whole_rows = {
        table.alias_or_name.lower()
        for table in resolved.find_all(exp.Table)
        if catalog.hidden_columns.get(table.name)
    }
    for column in resolved.find_all(exp.TableColumn, exp.Column):
        if not column.args.get("table") and column.name.lower() in whole_rows:
            raise ValueError(
                f"整行引用 {column.name!r} 会带出未登记为可分析的列，请只选择具体的列"
            )
    for scope in traverse_scope(resolved):
        for column in scope.columns:
            source, outer = None, scope
            while source is None and outer is not None and column.table:
                # A correlated name (c.phone inside EXISTS) belongs to an outer scope.
                source, outer = outer.sources.get(column.table), outer.parent
            if isinstance(source, exp.Table):
                closed = column.name in catalog.hidden_columns.get(source.name, ())
            else:
                # Unresolved (unknown or ambiguous): refuse if it could be a hidden one.
                closed = source is None and column.name.lower() in hidden_names
            if closed:
                raise ValueError(f"列 {column.name!r} 未登记为可分析列，不允许查询")


def _parse_single_select(sql: str) -> exp.Select:
    try:
        statements = sqlglot.parse(sql, read="postgres")
    except (ParseError, TokenError) as error:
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
        "format",
        "space",
    }
)


# sqlglot 认识、但会泄露信息（version()、current_user 等）、凭空造出大量行或被改写的函数节点
_DENIED_FUNCTION_NODES = tuple(
    getattr(exp, name)
    for name in (
        "CurrentUser",
        "SessionUser",
        "CurrentDatabase",
        "CurrentSchema",
        "CurrentSchemas",
        "CurrentVersion",
        "DateBin",  # its last argument is read as a word, not as a column
        "GenerateDateArray",
        "GenerateSeries",
        "GenerateTimestampArray",
        "Uuid",  # uuid(x) is written back as a random value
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


# PostgreSQL evaluates these bare words; sqlglot reads some of them as columns.
_SERVER_KEYWORDS = frozenset(
    {
        "user",
        "current_user",
        "session_user",
        "system_user",
        "current_role",
        "current_catalog",
        "current_schema",
    }
)


def _validate_no_server_keywords(sql: str) -> None:
    """Checked on tokens: the word is parsed into a different node in each place.

    "user", t.user and AS user are ordinary names, and a quoted token's source
    text keeps its quotes, so only the bare keyword matches.
    """
    before = None
    for token in sqlglot.tokenize(sql, read="postgres"):
        word = sql[token.start : token.end + 1].lower()
        if word in _SERVER_KEYWORDS and before not in (TokenType.DOT, TokenType.ALIAS):
            raise ValueError(
                f"{word} 是数据库账号或库信息，不允许查询；如果是列名，请加表名前缀"
            )
        before = token.token_type


def _validate_no_ambiguous_syntax(statement: exp.Select) -> None:
    """Refuse what sqlglot reads differently from PostgreSQL."""
    for node in statement.walk():
        if isinstance(node, exp.Parameter | exp.Placeholder):
            raise ValueError("不允许使用参数占位符或 @ 运算符")  # noqa: TRY004
        if node.args.get("return_type"):
            raise ValueError("JSON 函数不允许使用 RETURNING 指定类型")


# 与“不认识的函数默认拒绝”同理：regclass、oid 等类型会把编号变成表名、账号名。
_ALLOWED_CAST_TYPES = frozenset(
    {
        exp.DataType.Type.TEXT,
        exp.DataType.Type.VARCHAR,
        exp.DataType.Type.CHAR,
        exp.DataType.Type.NCHAR,
        exp.DataType.Type.BPCHAR,
        exp.DataType.Type.SMALLINT,
        exp.DataType.Type.INT,
        exp.DataType.Type.BIGINT,
        exp.DataType.Type.DECIMAL,
        exp.DataType.Type.FLOAT,
        exp.DataType.Type.DOUBLE,
        exp.DataType.Type.MONEY,
        exp.DataType.Type.BOOLEAN,
        exp.DataType.Type.DATE,
        exp.DataType.Type.TIME,
        exp.DataType.Type.TIMETZ,
        exp.DataType.Type.TIMESTAMP,
        exp.DataType.Type.TIMESTAMPTZ,
        exp.DataType.Type.INTERVAL,
        exp.DataType.Type.UUID,
        exp.DataType.Type.JSON,
        exp.DataType.Type.JSONB,
        exp.DataType.Type.ARRAY,  # its element type is a DataType of its own
    }
)
# These pad with spaces up to their length, like lpad.
_PADDED_TYPES = frozenset(
    {exp.DataType.Type.CHAR, exp.DataType.Type.NCHAR, exp.DataType.Type.BPCHAR}
)
_MAX_PADDED_LENGTH = 1000


def _validate_cast_types(statement: exp.Select) -> None:
    for data_type in statement.find_all(exp.DataType):
        kind = data_type.this
        # "interval day to second" is a DataType around an Interval, and its
        # "day to second" is an IntervalSpan, itself a DataType.
        if kind not in _ALLOWED_CAST_TYPES and not (
            isinstance(kind, exp.Interval) or isinstance(data_type, exp.IntervalSpan)
        ):
            raise ValueError(
                f"不允许转换为类型 {data_type.sql(dialect='postgres')}；"
                "请去掉类型转换直接比较，或改用文本、数字、日期类型"
            )
        if kind in _PADDED_TYPES and not all(
            _is_short_length(param) for param in data_type.expressions
        ):
            raise ValueError(f"定长文本类型的长度不能超过 {_MAX_PADDED_LENGTH}")


def _is_short_length(param: exp.Expression) -> bool:
    # PostgreSQL 16 reads 10_000_000 as one number; sqlglot splits it in two.
    length = param.this
    return (
        isinstance(length, exp.Literal)
        and length.is_int
        and not param.args.get("expression")
        and int(length.this) <= _MAX_PADDED_LENGTH
    )


def _validate_no_credentials(statement: exp.Select) -> None:
    for column in statement.find_all(exp.Column):
        if CREDENTIAL_COLUMN.search(column.name):
            raise ValueError(f"列 {column.name!r} 是账号凭据，不允许查询")


def _secret_column(table: exp.Table, catalog: SnapshotCatalog) -> str | None:
    return next(
        (
            name
            for name in catalog.columns_for(table.name)
            if CREDENTIAL_COLUMN.search(name)
        ),
        None,
    )


def _table_reference(table: exp.Table) -> str:
    """The name the query refers to the table by, as PostgreSQL folds it."""
    alias = table.args.get("alias")
    return (
        _folded(alias.this)
        if isinstance(alias, exp.TableAlias)
        else _folded(table.this)
    )


def _validate_no_starred_credentials(
    statement: exp.Select, catalog: SnapshotCatalog
) -> None:
    """SELECT * / u.* / a bare u (PostgreSQL's whole-row value) would bring the
    secrets along: check the physical tables the SELECT itself reads (an outer
    * over a CTE is checked where the CTE reads the table)."""
    for select in statement.find_all(exp.Select):
        sources = [getattr(select.args.get("from_"), "this", None)]
        sources += [join.this for join in select.args.get("joins") or []]
        tables = {
            _table_reference(source): source
            for source in sources
            if isinstance(source, exp.Table)
            and _folded(source.this) not in _visible_cte_names(source)
        }
        starred: list[exp.Table] = []
        for projection in select.expressions:
            if isinstance(projection, exp.Star):
                starred += tables.values()
            elif isinstance(projection, exp.Column) and isinstance(
                projection.this, exp.Star
            ):
                table = tables.get(_folded(projection.args.get("table")))
                starred += [table] if table is not None else []
        for column in select.find_all(exp.Column):
            name = (
                _folded(column.this) if isinstance(column.this, exp.Identifier) else ""
            )
            if column.table or name not in tables:
                continue
            # A real column of the same name wins over the whole-row value.
            if not any(
                name in {c.lower() for c in catalog.columns_for(t.name)}
                for t in tables.values()
            ):
                starred.append(tables[name])
        for table in starred:
            secret = _secret_column(table, catalog)
            if secret:
                raise ValueError(
                    f"表 {table.name!r} 含账号凭据列 {secret!r}，不允许整行查询"
                )


def _source_select(source: exp.Expression | None) -> exp.Expression | None:
    """The SELECT behind a subquery or a visible CTE name; None for a table."""
    select: exp.Expression | None = None
    if isinstance(source, exp.Subquery):
        select = source.this
    elif isinstance(source, exp.Table) and not source.db:
        name = _folded(source.this)
        if name in _visible_cte_names(source):
            node = source.parent
            while node is not None and select is None:
                with_ = node.args.get("with_") if node.args else None
                for cte in getattr(with_, "expressions", []) or []:
                    if _cte_name(cte) == name:
                        select = cte.this
                        break
                node = node.parent
    return select


def _has_aggregate(node: exp.Expression) -> bool:
    """An aggregate of this SELECT's own rows: COUNT(*) OVER () keeps every row
    and a nested (SELECT COUNT(*) ...) belongs to another query."""
    if isinstance(node, exp.Window | exp.Select | exp.Subquery):
        return False
    if isinstance(node, exp.AggFunc):
        return True
    return any(_has_aggregate(child) for child in node.iter_expressions())


def _aggregates(select: exp.Expression | None) -> bool:
    # A UNION is not an exp.Select, so it never counts as aggregated.
    return isinstance(select, exp.Select) and any(
        _has_aggregate(expression) for expression in select.expressions
    )


def _aggregated_source(source: exp.Expression | None) -> bool:
    """A CTE or subquery that aggregates, so it holds few rows: "当月, 上月"."""
    select = _source_select(source)
    return isinstance(select, exp.Select) and (
        bool(select.args.get("group")) or _aggregates(select)
    )


def _one_row_source(source: exp.Expression | None) -> bool:
    """An aggregate without GROUP BY: exactly one row, so it multiplies nothing."""
    select = _source_select(source)
    return (
        isinstance(select, exp.Select)
        and not select.args.get("group")
        and _aggregates(select)
    )


def _validate_joins_have_conditions(statement: exp.Select) -> None:
    """W0-16 (option A): a join needs ON or USING; CROSS JOIN and tables listed
    with commas multiply row counts before any limit applies.  Aggregated CTEs
    or subqueries ("当月, 上月, 去年同期") may still be put side by side.

    Each SELECT walks its own joins in order and tracks what the rows so far
    are, so FROM one_row, orders o1, orders o2 still refuses o1 × o2."""
    for select in statement.find_all(exp.Select):
        left = getattr(select.args.get("from_"), "this", None)
        left_one_row, left_aggregated = _one_row_source(left), _aggregated_source(left)
        for join in select.args.get("joins") or []:
            right = join.this
            right_one_row = _one_row_source(right)
            right_aggregated = _aggregated_source(right)
            conditioned = (join.args.get("on") or join.args.get("using")) and (
                join.args.get("kind", "").upper() != "CROSS"
            )
            if not conditioned and not (
                left_one_row or right_one_row or (left_aggregated and right_aggregated)
            ):
                raise ValueError("表之间必须用 JOIN … ON 写明连接条件，不允许直接相乘")
            # A LEFT JOIN on a one-row side can still return many rows.
            left_one_row = left_one_row and right_one_row and not conditioned
            left_aggregated = left_aggregated and right_aggregated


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
