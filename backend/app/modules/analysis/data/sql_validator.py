"""Read-only SQL validation with a tenant snapshot table boundary.

W0-16: the text is read with PostgreSQL 16's own grammar (pglast) and executed as
it stands, so what is checked is what runs.  Everything here lists what is
accepted: a node, function, operator, type or name nobody listed is refused.
"""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import pglast.ast
from app.modules.analysis.catalog.semantic_catalog import (
    allowed_columns,
    is_allowed_table,
)
from app.modules.analysis.catalog.snapshot_catalog import (
    CREDENTIAL_COLUMN,
    SnapshotCatalog,
)
from pglast import parse_sql
from pglast.enums import (
    A_Expr_Kind,
    CoercionForm,
    LimitOption,
    SetOperation,
    SQLValueFunctionOp,
)
from pglast.parser import ParseError, scan

# Every attribute of a pglast node is typed "anything or None".
ast: Any = pglast.ast
Node = Any

# The parser crashes the whole process on nesting about 9000 levels deep; the
# longest real query so far has 1091 characters.
_MAX_SQL_LENGTH = 10_000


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
    statement, _ = _parse_single_select(sql)
    try:
        _validate_structure(statement)
        names = _Names(sql, allowed_tables, catalog)
        names.select(statement, None, {})
    except RecursionError as error:
        raise ValueError("SQL 嵌套层数太多，请拆开或简化") from error
    if not names.physical_tables:
        raise ValueError("查询必须包含业务数据表")
    if names.multiplied:
        raise ValueError("表之间必须用 JOIN … ON 写明连接条件，不允许直接相乘")


def validate_registered_columns(sql: str, catalog: SnapshotCatalog) -> None:
    """N-13 alone, for repository SQL whose other rules are fixed in code."""
    if not catalog.hidden_columns:
        return
    statement, _ = _parse_single_select(sql)
    _Names(sql, set(catalog.tables), catalog).select(statement, None, {})


def _parse_single_select(sql: str) -> tuple[Node, str]:
    """The one SELECT in the text, and its own text without the closing ";"."""
    if "\0" in sql:  # the parser stops there and would not see the rest
        raise ValueError("SQL语法错误: 含有空字符")
    if len(sql) > _MAX_SQL_LENGTH:
        raise ValueError(f"SQL 不能超过 {_MAX_SQL_LENGTH} 个字符，请简化")
    try:
        statements = parse_sql(sql)
        tokens = [t for t in scan(sql) if not t.name.endswith("_COMMENT")]
    except ParseError as error:
        raise ValueError(f"SQL语法错误: {error}") from error
    if not statements:
        raise ValueError("SQL不能为空")
    if len(statements) != 1:
        raise ValueError("不允许执行多条SQL语句")
    raw = statements[0]
    statement = raw.stmt
    if (
        not isinstance(statement, ast.SelectStmt)
        or statement.op != SetOperation.SETOP_NONE
        or statement.valuesLists
        or tokens[0].name not in ("SELECT", "WITH")
    ):
        raise ValueError("仅允许SELECT语句")
    _validate_plain_tokens(sql, tokens)
    end = raw.stmt_location + raw.stmt_len if raw.stmt_len else len(sql)
    return statement, sql[raw.stmt_location : end]


_PLAIN_NUMBER = re.compile(r"[\d.]+(?:[eE][+-]?\d+)?")


def _validate_plain_tokens(sql: str, tokens: list[Any]) -> None:
    """The metric and evidence checks read the same text with sqlglot, which
    misreads these: 1_000 as 1 AS _000, U&'x' as U & 'x', and so on."""
    previous = ""
    for token in tokens:
        text = sql[token.start : token.end + 1]
        if (
            token.name in ("USCONST", "UIDENT", "BCONST", "XCONST")
            or (token.name == "SCONST" and not text.startswith("'"))
            or (
                token.name in ("ICONST", "FCONST") and not _PLAIN_NUMBER.fullmatch(text)
            )
            or (token.name == "TABLE" and previous != "AS")
        ):
            raise ValueError(
                f"不支持的写法 {text[:40]}：字符串请用普通单引号，"
                "数字不要带下划线或进制前缀，查询请用 SELECT"
            )
        previous = token.name


_ALLOWED_NODES = (
    *(ast.SelectStmt, ast.WithClause, ast.CommonTableExpr, ast.ResTarget),
    *(ast.RangeVar, ast.RangeSubselect, ast.RangeFunction, ast.JoinExpr, ast.Alias),
    *(ast.ColumnRef, ast.A_Star, ast.A_Const, ast.Integer, ast.Float, ast.Boolean),
    *(ast.String, ast.A_Expr, ast.BoolExpr, ast.NullTest, ast.BooleanTest),
    *(ast.CaseExpr, ast.CaseWhen, ast.CoalesceExpr, ast.MinMaxExpr, ast.SubLink),
    *(ast.FuncCall, ast.NamedArgExpr, ast.WindowDef, ast.SortBy, ast.GroupingSet),
    *(ast.GroupingFunc, ast.TypeCast, ast.TypeName, ast.CollateClause, ast.RowExpr),
    *(ast.A_ArrayExpr, ast.A_Indirection, ast.A_Indices, ast.SQLValueFunction),
)
_WRITES = "查询中不允许包含写入或结构修改语句"
_REFUSED_NODES = {
    ast.InsertStmt: _WRITES,
    ast.UpdateStmt: _WRITES,
    ast.DeleteStmt: _WRITES,
    ast.MergeStmt: _WRITES,
    ast.IntoClause: _WRITES,
    ast.LockingClause: "查询中不允许加锁（FOR UPDATE / FOR SHARE）",
    ast.ParamRef: "不允许使用参数占位符",
}


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_AGGREGATES = _words(
    """
    any_value array_agg avg bit_and bit_or bit_xor bool_and bool_or corr count
    covar_pop covar_samp json_agg json_object_agg jsonb_object_agg max min mode
    percentile_cont percentile_disc regr_avgx regr_avgy regr_count regr_intercept
    regr_r2 regr_slope regr_sxx regr_sxy regr_syy stddev stddev_pop stddev_samp
    string_agg sum var_pop var_samp variance
    """
)
# 黑名单只能拦已知的坏函数；PostgreSQL 内置函数太多（如 database_to_xml 不点名任何表
# 就能导出整库，lpad、format 能在超时前撑出上 GB 的单个值），所以没列出的一律拒绝。
_ALLOWED_FUNCTIONS = _AGGREGATES | _words(
    """
    abs acos acosh ascii asin asinh atan atan2 atanh bit_length cbrt ceil ceiling
    char_length character_length chr concat concat_ws cos cosh cot date date_part
    date_trunc decode degrees div encode exp extract floor initcap justify_days
    justify_hours justify_interval left length ln log log10 lower ltrim make_interval
    make_time make_timestamp md5 mod normalize now overlaps overlay pi position pow
    power radians random regexp_count regexp_instr regexp_like regexp_replace replace
    reverse right round rtrim sha256 sha384 sha512 sign sin sinh split_part sqrt
    starts_with strpos substr substring tan tanh to_char to_date to_hex to_number
    to_timestamp translate trunc upper width_bucket array_append array_cat
    array_length array_prepend array_remove array_to_string string_to_array unnest
    json_extract_path json_extract_path_text json_strip_nulls cume_dist dense_rank
    first_value lag last_value lead nth_value ntile percent_rank rank row_number
    """
)
# What the grammar itself writes for AT TIME ZONE, TRIM, LIKE … ESCAPE, SIMILAR TO.
_ESCAPES = frozenset({"like_escape", "similar_to_escape"})
_SYNTAX_FUNCTIONS = _ALLOWED_FUNCTIONS | {"timezone", "btrim"}

_ALLOWED_OPERATORS = _words(
    """
    + - * / % ^ = <> < > <= >= || ~ ~* !~ !~* ~~ ~~* !~~ !~~* -> ->> #> #>> @> <@ ? ?|
    ?& && | & # << >>
    """
)
_ALLOWED_PREFIX_OPERATORS = frozenset("+-~")
_BETWEEN = (
    A_Expr_Kind.AEXPR_BETWEEN,
    A_Expr_Kind.AEXPR_NOT_BETWEEN,
    A_Expr_Kind.AEXPR_BETWEEN_SYM,
    A_Expr_Kind.AEXPR_NOT_BETWEEN_SYM,
)

# 与函数同理：regclass、oid 等类型会把编号变成表名、账号名。
_ALLOWED_CAST_TYPES = _words(
    """
    text varchar bpchar int2 int4 int8 numeric float4 float8 money bool date time
    timetz timestamp timestamptz interval uuid json jsonb
    """
)
_MAX_PADDED_LENGTH = 1000  # char(n) pads with spaces up to n, like lpad
# sqlglot reads INTERVAL 'P1M' as one minute and '1 week ago' as one week ahead.
_MISREAD_INTERVAL = re.compile(r"^\s*[p@]|\bago\s*$", re.IGNORECASE)

# user, current_role, current_catalog, … are the other values of this node.
_CLOCK = frozenset(
    op
    for op in SQLValueFunctionOp
    if op.name.startswith(("SVFOP_CURRENT_DATE", "SVFOP_CURRENT_TIME", "SVFOP_LOCAL"))
)


def _children(node: Node) -> Iterator[Node]:
    for name in node:
        yield from _nodes(getattr(node, name))


def _nodes(value: Any) -> Iterator[Node]:
    if isinstance(value, ast.Node):
        yield value
    elif isinstance(value, tuple):
        for item in value:
            yield from _nodes(item)


def _validate_structure(statement: Node) -> None:
    """Rules that need no names resolved, on every node wherever it stands."""
    pending: list[Node] = [statement]
    while pending:
        node = pending.pop()
        kind = type(node)
        if kind not in _ALLOWED_NODES:
            raise ValueError(
                _REFUSED_NODES.get(kind, f"不支持的 SQL 写法（{kind.__name__}）")
            )
        if isinstance(node, ast.FuncCall):
            _validate_function(node)
        elif isinstance(node, ast.TypeName):
            _validate_type(node)
        elif isinstance(node, ast.TypeCast):
            _validate_interval(node)
        elif isinstance(node, ast.A_Expr) and node.kind not in _BETWEEN:
            _validate_operator(node.name, prefix=node.lexpr is None)
        elif isinstance(node, ast.SubLink) and node.operName:
            _validate_operator(node.operName)
        elif isinstance(node, ast.SortBy) and node.useOp:
            raise ValueError("ORDER BY 请用 ASC 或 DESC，不允许 USING")
        elif isinstance(node, ast.SQLValueFunction) and node.op not in _CLOCK:
            raise ValueError(
                "不允许查询数据库账号或库信息；如果 user 等是列名，请加表名前缀"
            )
        elif (
            isinstance(node, ast.RowExpr)
            and node.row_format != CoercionForm.COERCE_IMPLICIT_CAST
        ):
            raise ValueError("函数 row 不允许在业务查询中使用")
        elif isinstance(node, ast.CollateClause) and len(node.collname) != 1:
            raise ValueError("COLLATE 不允许指定 Schema")
        elif isinstance(node, ast.ColumnRef):
            _validate_no_credential(_last_name(node.fields))
        pending.extend(_children(node))


def _last_name(names: tuple[Node, ...]) -> str:
    return names[-1].sval if isinstance(names[-1], ast.String) else ""


def _validate_no_credential(column: str) -> None:
    if CREDENTIAL_COLUMN.search(column):
        raise ValueError(f"列 {column!r} 是账号凭据，不允许查询")


def _validate_function(node: Node) -> None:
    *schema, name = (part.sval for part in node.funcname)
    if schema:
        allowed = schema == ["pg_catalog"] and (
            name in _ESCAPES
            or (
                node.funcformat == CoercionForm.COERCE_SQL_SYNTAX
                and name in _SYNTAX_FUNCTIONS
            )
        )
    else:
        allowed = name in _ALLOWED_FUNCTIONS
    if not allowed or node.func_variadic:
        raise ValueError(f"函数 {name} 不允许在业务查询中使用")
    if name == "date_trunc" and len(node.args or ()) != 2:
        # The derived monthly figures cannot see a third argument.
        raise ValueError(
            "date_trunc 只能写两个参数，时区请改写成 列 AT TIME ZONE '时区'"
        )


def _validate_operator(names: tuple[Node, ...], *, prefix: bool = False) -> None:
    allowed = _ALLOWED_PREFIX_OPERATORS if prefix else _ALLOWED_OPERATORS
    if len(names) != 1 or names[0].sval not in allowed:
        raise ValueError(f"不允许使用运算符 {names[-1].sval}")


def _validate_type(node: Node) -> None:
    *schema, name = (part.sval for part in node.names or (ast.String(""),))
    if (
        name not in _ALLOWED_CAST_TYPES
        or schema not in ([], ["pg_catalog"])
        or node.setof
        or node.pct_type
        # interval(0) '1 day': sqlglot takes the precision for the value.
        or (name == "interval" and len(node.typmods or ()) > 1)
    ):
        raise ValueError(
            f"不允许转换为类型 {name}；"
            "请去掉类型转换直接比较，或改用文本、数字、日期类型"
        )
    if name == "bpchar" and not all(
        isinstance(length, ast.A_Const)
        and isinstance(length.val, ast.Integer)
        and length.val.ival <= _MAX_PADDED_LENGTH
        for length in node.typmods or ()
    ):
        raise ValueError(f"定长文本类型的长度不能超过 {_MAX_PADDED_LENGTH}")


def _validate_interval(node: Node) -> None:
    if (
        _last_name(node.typeName.names) == "interval"
        and isinstance(node.arg, ast.A_Const)
        and isinstance(node.arg.val, ast.String)
        and _MISREAD_INTERVAL.search(node.arg.val.sval)
    ):
        raise ValueError("INTERVAL 请写成 '1 month' 这样的形式，不用 'P1M' 或 'ago'")


class _Shape(NamedTuple):
    """How many rows a source may hold, for the join rule."""

    one_row: bool = False  # an aggregate without GROUP BY multiplies nothing
    aggregated: bool = False  # so it holds few rows: "当月, 上月"


class _Output(NamedTuple):
    """What a query returns: (name, certain) in order.

    PostgreSQL names computed columns by rules of its own.  Such a name is only a
    guess here and must not hide an outer column of the same name.
    """

    columns: list[tuple[str, bool]]
    in_order: bool = True  # False after a star: the catalog keeps no column order
    open_ended: bool = False  # may have columns not listed here
    shape: _Shape = _Shape()


class _Source(NamedTuple):
    """One FROM item, by the name the query refers to it."""

    name: str
    certain: frozenset[str] = frozenset()
    likely: frozenset[str] = frozenset()
    hidden: frozenset[str] = frozenset()  # N-13: closed by an admin
    open_ended: bool = False
    is_table: bool = False


@dataclass
class _Scope:
    """The sources one part of a query can see, then those of the query around it."""

    sources: list[_Source]
    parent: "_Scope | None"
    ctes: dict[str, _Output]

    def levels(self) -> Iterator[list[_Source]]:
        scope: _Scope | None = self
        while scope is not None:
            yield scope.sources
            scope = scope.parent


_SYSTEM_COLUMNS = frozenset({"ctid", "xmin", "xmax", "cmin", "cmax", "tableoid"})


@dataclass
class _Names:
    """Resolves every name the way PostgreSQL does and checks what it reaches.

    N-13: an open customers.phone must not cover users.phone inside an EXISTS
    (#2107), so an unqualified name belongs to the innermost query that has it.
    A name found nowhere is refused: PostgreSQL would read t.f as the call f(t).
    """

    sql: str
    allowed_tables: set[str]
    catalog: SnapshotCatalog | None
    physical_tables: int = field(default=0, init=False)
    multiplied: bool = field(default=False, init=False)

    def select(
        self, node: Node, parent: _Scope | None, ctes: dict[str, _Output]
    ) -> _Output:
        ctes = dict(ctes)
        if node.withClause:
            self._with(node.withClause, parent, ctes)
        if node.op != SetOperation.SETOP_NONE:
            left = self.select(node.larg, parent, ctes)
            self.select(node.rarg, parent, ctes)
            # Its ORDER BY can only name the result's own columns; LIMIT and OFFSET
            # do not see those, only the query around it.
            self._expression(node.sortClause, _Scope([_source("", left)], None, ctes))
            for part in (node.limitCount, node.limitOffset):
                self._expression(part, _Scope([], parent, ctes))
            return left._replace(shape=_Shape())
        scope = _Scope([], parent, ctes)
        if node.valuesLists:
            if node.sortClause or node.limitCount or node.limitOffset:
                raise ValueError("VALUES 后面不允许 ORDER BY、LIMIT 或 OFFSET")
            self._expression(node.valuesLists, scope)
            width = len(node.valuesLists[0])
            return _Output([(f"column{n}", True) for n in range(1, width + 1)])

        shape: _Shape | None = None
        for item in node.fromClause or ():
            sources, item_shape = self._from(item, scope)
            shape = (
                item_shape if shape is None else self._joined(shape, item_shape, False)
            )
            scope.sources = scope.sources + sources
        output = self._output(node, scope)
        for part in (
            *(node.targetList, node.whereClause, node.havingClause),
            *(node.windowClause, node.limitCount, node.limitOffset),
        ):
            self._expression(part, scope)
        self._group_by(node.groupClause, scope, output)
        for key in (*(node.distinctClause or ()), *(node.sortClause or ())):
            self._output_or_input(key, scope, output)
        return output

    def _with(
        self, node: Node, parent: _Scope | None, ctes: dict[str, _Output]
    ) -> None:
        """Each CTE sees only those written before it: PostgreSQL reads its own
        name, or a later one, as the real table."""
        if node.recursive:
            raise ValueError("不允许使用递归查询（WITH RECURSIVE）")
        # Compared whatever the case: a catalog name may hold capitals.
        taken = {table.lower() for table in self.allowed_tables}
        if self.catalog is not None:
            taken |= {table.lower() for table in self.catalog.tables}
        for cte in node.ctes:
            # A CTE may not pass itself off as a business or system table.
            name = cte.ctename.lower()
            if name.startswith("pg_") or name in taken:
                raise ValueError(f"临时结果名 {name!r} 不能与数据表或系统表同名")
            output = self.select(cte.ctequery, parent, ctes)
            ctes[cte.ctename] = _renamed(output, cte.aliascolnames)

    def _from(self, node: Node, scope: _Scope) -> tuple[list[_Source], _Shape]:
        """The item's sources; ``scope`` holds those to its left (for LATERAL)."""
        if isinstance(node, ast.JoinExpr):
            return self._join(node, scope)
        alias = node.alias.aliasname if node.alias else ""
        renames = node.alias.colnames if node.alias else None
        if isinstance(node, ast.RangeSubselect):
            outer = scope if node.lateral else scope.parent
            output = self.select(node.subquery, outer, scope.ctes)
            return [_source(alias, _renamed(output, renames))], output.shape
        if isinstance(node, ast.RangeFunction):
            return [self._function(node, scope)], _Shape()
        if not isinstance(node, ast.RangeVar):
            raise ValueError(f"不支持的 SQL 写法（{type(node).__name__}）")  # noqa: TRY004
        if node.schemaname or node.catalogname:
            raise ValueError("不允许指定数据库或Schema")
        if node.relname in scope.ctes:
            output = scope.ctes[node.relname]
            source = _source(alias or node.relname, _renamed(output, renames))
            return [source], output.shape
        if renames:  # users AS u(a, b, c) would read a closed column as "c"
            raise ValueError("不允许给数据表的列整体改名，请在 SELECT 里用 AS")
        return [self._table(node, alias)], _Shape()

    def _table(self, node: Node, alias: str) -> _Source:
        name = node.relname
        self.physical_tables += 1
        if self.catalog is None and not is_allowed_table(name):
            raise ValueError(f"表 {name!r} 不在业务目录中")
        if self.catalog is not None and not self.catalog.has_table(name):
            raise ValueError(f"表 {name!r} 不在当前公司数据目录中")
        if name not in self.allowed_tables:
            raise ValueError(f"表 {name!r} 不在当前工具白名单中")
        if not self.sql.startswith((name, '"'), node.location):
            # The metric checks compare table names as written.
            raise ValueError(f"表名请按目录里的写法用小写：{name!r}")
        if self.catalog is None:
            return _Source(alias or name, allowed_columns(name), is_table=True)
        return _Source(
            alias or name,
            self.catalog.columns_for(name),
            hidden=self.catalog.hidden_columns.get(name, frozenset()),
            is_table=True,
        )

    def _function(self, node: Node, scope: _Scope) -> _Source:
        call = node.functions[0][0]
        if (
            len(node.functions) != 1
            or node.is_rowsfrom
            or node.ordinality
            or node.coldeflist
            or not isinstance(call, ast.FuncCall)
            or _last_name(call.funcname) != "unnest"
        ):
            raise ValueError("FROM 里只允许数据表、子查询和 unnest(...)")
        self._expression(call, scope)
        # Its columns depend on types unknown here, except those it is given.
        renames = (node.alias.colnames if node.alias else None) or ()
        return _Source(
            node.alias.aliasname if node.alias else "unnest",
            frozenset(column.sval for column in renames),
            open_ended=True,
        )

    def _join(self, node: Node, scope: _Scope) -> tuple[list[_Source], _Shape]:
        if node.isNatural:
            raise ValueError("表之间必须用 JOIN … ON 写明连接条件，不允许 NATURAL JOIN")
        if node.alias or node.join_using_alias:
            raise ValueError("不允许给整个 JOIN 起别名，请给每张表起别名")
        left, left_shape = self._from(node.larg, scope)
        beside = _Scope(scope.sources + left, scope.parent, scope.ctes)
        right, right_shape = self._from(node.rarg, beside)
        both = left + right
        for column in node.usingClause or ():
            _validate_no_credential(column.sval)
            if any(column.sval in source.hidden for source in both):
                raise ValueError(_closed(column.sval))
        # ON sees its own two sides only, not what is joined later or listed before.
        self._expression(node.quals, _Scope(both, scope.parent, scope.ctes))
        conditioned = bool(node.quals or node.usingClause)
        return both, self._joined(left_shape, right_shape, conditioned)

    def _joined(self, left: _Shape, right: _Shape, conditioned: bool) -> _Shape:
        """W0-16 (option A): a join needs ON or USING; CROSS JOIN and tables listed
        with commas multiply row counts before any limit applies.  Aggregated CTEs
        or subqueries ("当月, 上月, 去年同期") may still be put side by side."""
        if not conditioned and not (
            left.one_row or right.one_row or (left.aggregated and right.aggregated)
        ):
            self.multiplied = True
        return _Shape(
            # A LEFT JOIN on a one-row side can still return many rows.
            one_row=left.one_row and right.one_row and not conditioned,
            aggregated=left.aggregated and right.aggregated,
        )

    def _output(self, node: Node, scope: _Scope) -> _Output:
        columns: list[tuple[str, bool]] = []
        in_order, open_ended = True, False
        for target in node.targetList or ():
            value = target.val
            if isinstance(value, ast.ColumnRef) and isinstance(
                value.fields[-1], ast.A_Star
            ):
                in_order = False
                for source in self._starred(value, scope):
                    columns += [(name, True) for name in source.certain]
                    columns += [(name, False) for name in source.likely]
                    open_ended = open_ended or source.open_ended
            else:
                columns.append((target.name, True) if target.name else _named(value))
        aggregates = any(_has_aggregate(t.val) for t in node.targetList or ())
        shape = _Shape(
            one_row=aggregates and not node.groupClause,
            aggregated=aggregates or bool(node.groupClause),
        )
        return _Output(columns, in_order, open_ended, shape)

    def _expression(self, node: Node, scope: _Scope) -> None:
        if isinstance(node, tuple):
            for item in node:
                self._expression(item, scope)
        elif isinstance(node, ast.ColumnRef):
            self._column(node, scope)
        elif isinstance(node, ast.SelectStmt):
            self.select(node, scope, scope.ctes)
        elif isinstance(node, ast.Node):
            for child in _children(node):
                self._expression(child, scope)
            if isinstance(node, ast.A_Indirection) and any(
                isinstance(step, ast.String | ast.A_Star) for step in node.indirection
            ):
                # (value).name also calls the function "name" on the value.
                raise ValueError("不允许用 (值).名称 取字段，请直接选择列")

    def _group_by(self, node: Node, scope: _Scope, output: _Output) -> None:
        """A bare name is an input column first, then an output column."""
        for key in node or ():
            if isinstance(key, ast.GroupingSet):
                self._group_by(key.content, scope, output)
                continue
            name = _bare_name(key)
            if name and not any(
                name in source.certain or name in source.hidden
                for source in scope.sources
            ):
                self._output_or_input(key, scope, output)
            else:
                self._expression(key, scope)

    def _output_or_input(self, key: Node, scope: _Scope, output: _Output) -> None:
        """ORDER BY and DISTINCT ON: a bare name is an output column first."""
        name = _bare_name(key.node if isinstance(key, ast.SortBy) else key)
        if name and (name, True) in output.columns:
            return
        if name and (name, False) in output.columns:
            self._bare_column(name, scope, maybe=True)
            return
        self._expression(key, scope)

    def _column(self, node: Node, scope: _Scope) -> None:
        if isinstance(node.fields[-1], ast.A_Star):
            for source in self._starred(node, scope):
                self._whole_row(source)
        elif len(node.fields) == 1:
            self._bare_column(node.fields[0].sval, scope)
        elif len(node.fields) == 2:
            name = node.fields[1].sval
            for source in self._referenced(node.fields[0].sval, scope):
                if name in source.hidden:
                    raise ValueError(_closed(name))
                if name not in source.certain and name not in source.likely:
                    raise ValueError(
                        f"查询引用了不存在的列：{source.name}.{name}；"
                        "unnest 的结果请写成 AS 别名(列名)"
                    )
        else:
            raise ValueError("列名前不允许指定数据库或Schema")

    def _bare_column(self, name: str, scope: _Scope, *, maybe: bool = False) -> None:
        if name in _SYSTEM_COLUMNS:
            raise ValueError(f"系统列 {name!r} 不允许查询")
        for sources in scope.levels():
            if any(name in source.hidden for source in sources):
                raise ValueError(_closed(name))
            if any(name in source.certain for source in sources):
                return
            maybe = maybe or any(source.open_ended for source in sources)
        for sources in scope.levels():
            rows = [source for source in sources if source.name == name]
            for source in rows:
                self._whole_row(source)
            if rows:
                return
        if not maybe:
            raise ValueError(f"查询引用了数据目录中不存在的列：{name}")

    def _referenced(self, name: str, scope: _Scope) -> list[_Source]:
        for sources in scope.levels():
            found = [source for source in sources if source.name == name]
            if found:
                return found
        raise ValueError(f"查询引用了不存在的表或别名：{name}")

    def _starred(self, node: Node, scope: _Scope) -> list[_Source]:
        if len(node.fields) == 1:
            return scope.sources
        if len(node.fields) == 2:
            return self._referenced(node.fields[0].sval, scope)
        raise ValueError("列名前不允许指定数据库或Schema")

    def _whole_row(self, source: _Source) -> None:
        """*, u.*, or a bare u (u::text): the row, closed columns included."""
        if source.hidden:
            raise ValueError(
                f"整行引用 {source.name!r} 会带出未登记为可分析的列，请只选择具体的列"
            )
        secret = next(filter(CREDENTIAL_COLUMN.search, sorted(source.certain)), None)
        if source.is_table and secret:
            raise ValueError(
                f"表 {source.name!r} 含账号凭据列 {secret!r}，不允许整行查询"
            )


def _closed(column: str) -> str:
    return f"列 {column!r} 未登记为可分析列，不允许查询"


def _bare_name(node: Node) -> str:
    if isinstance(node, ast.ColumnRef) and len(node.fields) == 1:
        return _last_name(node.fields)
    return ""


def _named(value: Node) -> tuple[str, bool]:
    """The name PostgreSQL gives a column without AS, and whether it is certain."""
    while isinstance(value, ast.TypeCast | ast.CollateClause | ast.A_Indirection):
        value = value.arg
    if isinstance(value, ast.ColumnRef):
        return _last_name(value.fields), True
    if isinstance(value, ast.FuncCall):
        return _last_name(value.funcname), False
    if isinstance(value, ast.CoalesceExpr):
        return "coalesce", False
    return ("case" if isinstance(value, ast.CaseExpr) else ""), False


def _renamed(output: _Output, names: Iterable[Node] | None) -> _Output:
    """AS t(a, b) renames columns by position."""
    if not names:
        return output
    given = [(name.sval, True) for name in names]
    if not output.in_order or len(given) > len(output.columns):
        raise ValueError("AS 别名(列名…) 需要里面逐列写出，不能用 *，且个数不能超出")
    return output._replace(columns=given + output.columns[len(given) :])


def _source(name: str, output: _Output) -> _Source:
    return _Source(
        name,
        frozenset(column for column, certain in output.columns if certain),
        frozenset(column for column, certain in output.columns if not certain) - {""},
        open_ended=output.open_ended or not all(c for _, c in output.columns),
    )


def _has_aggregate(node: Node) -> bool:
    """An aggregate of this SELECT's own rows: COUNT(*) OVER () keeps every row
    and a nested (SELECT COUNT(*) ...) belongs to another query."""
    if isinstance(node, ast.SubLink) or (isinstance(node, ast.FuncCall) and node.over):
        return False
    if isinstance(node, ast.FuncCall) and _last_name(node.funcname) in _AGGREGATES:
        return True
    return any(_has_aggregate(child) for child in _children(node))


def with_row_limit(sql: str, max_rows: int) -> str:
    """The query's own text with at most ``max_rows`` rows.

    Nothing is written back from the tree: a clause is added after the text, or
    the text is put in brackets.  The new line ends a trailing "--" comment.
    """
    statement, text = _parse_single_select(sql)
    if statement.limitCount is None:
        text = f"{text}\nLIMIT {max_rows}"
    elif not _is_bounded(statement, max_rows):
        text = f"SELECT * FROM (\n{text}\n) AS limited LIMIT {max_rows}"
    if not _is_bounded(_parse_single_select(text)[0], max_rows):
        raise ValueError("无法给查询加上行数上限，请写成 LIMIT 数字")
    return text


def _is_bounded(statement: Node, max_rows: int) -> bool:
    limit = statement.limitCount
    return (
        statement.limitOption == LimitOption.LIMIT_OPTION_COUNT
        and isinstance(limit, ast.A_Const)
        and isinstance(limit.val, ast.Integer)
        and 0 <= limit.val.ival <= max_rows
    )
