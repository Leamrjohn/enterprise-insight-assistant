"""安全的只读SQL执行器"""

import logging
import math
import re
from decimal import Decimal
from typing import LiteralString, TypedDict, cast

import psycopg
import sqlglot
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_validator import _parse_single_select, validate_sql
from app.modules.organizations.connections import (
    ConnectionNotAllowed,
    resolve_connection,
)
from app.modules.organizations.models import BusinessDataSource
from psycopg import sql as psycopg_sql
from sqlglot import TokenType, exp
from sqlglot.errors import TokenError

logger = logging.getLogger(__name__)


def _apply_row_limit(sql: str, max_rows: int) -> str:
    """Keep a bounded top-level LIMIT or enforce the execution cap.

    Always returns SQL written back from the tree the validator checked, never
    the original text, so PostgreSQL cannot read it another way.  sqlglot can
    also write a tree back wrongly, so the result must parse to the same tree.
    """
    statement = _parse_single_select(sql.strip())
    for frame in statement.find_all(exp.WindowSpec):
        if not frame.args.get("end"):  # "ROWS 6 PRECEDING" is written back in full
            frame.set("end", "CURRENT ROW")
    limit = getattr(statement.args.get("limit"), "expression", None)
    if not (
        isinstance(limit, exp.Literal) and limit.is_int and int(limit.this) <= max_rows
    ):
        statement = statement.limit(max_rows)

    written = statement.sql(dialect="postgres", comments=False)
    if not _reads_the_same(sql, written, statement):
        raise ValueError(
            "SQL 里有无法可靠执行的写法，请改用常见写法："
            "不用 $$ 或 E'' 字符串、数字下划线、ISO 时间间隔和带时区的 date_trunc，"
            "取余写成带括号的 (a % b)，加减日期用 + INTERVAL '1 day'"
        )
    return written


def _without_round_casts(statement: exp.Select) -> exp.Select:
    """sqlglot writes ROUND(AVG(x), 2) back as ROUND(CAST(AVG(x) AS DECIMAL), 2)."""
    statement = statement.copy()
    for node in list(statement.find_all(exp.Round)):
        value = node.this
        if isinstance(value, exp.Cast) and value.to == exp.DataType.build("decimal"):
            node.set("this", value.this)
    return statement


def _reads_the_same(sql: str, written: str, statement: exp.Select) -> bool:
    try:
        reread = _parse_single_select(written)
        if _without_round_casts(reread) != _without_round_casts(statement):
            return False
    except (ValueError, TokenError):
        return False
    # What the parser itself dropped never reached the tree: a third argument of
    # date_trunc, the unit of INTERVAL 'P1M', the rest of 1_000.
    lowered = written.lower()
    before = None
    for token in sqlglot.tokenize(sql, read="postgres"):
        if token.token_type is TokenType.STRING and (
            token.text.replace("'", "''").lower() not in lowered
        ):
            return False
        if (
            before is not None
            and before.token_type is TokenType.NUMBER
            and token.token_type is TokenType.VAR
            and token.start == before.end + 1
        ):
            return False
        before = token
    return True


# W0-16 (user approved #2031): not inside a longer digit run, so an order
# number such as 20251213888888888 keeps its digits.
_MOBILE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# An integer is a phone number only in a column named like one: an 11-digit
# amount must stay a number.
_PHONE_COLUMN = re.compile(r"手机|电话|mobile|phone|tel", re.IGNORECASE)


def _mask_mobile(match: re.Match[str]) -> str:
    return match[0][:3] + "****" + match[0][7:]


def _mask_sensitive_rows(rows, columns=()):
    """对两个只读执行路径使用同一套展示脱敏规则。

    W0-16: NaN and infinity become None; a database JSON column rejects them.
    """
    phone_columns = {
        index for index, name in enumerate(columns) if _PHONE_COLUMN.search(str(name))
    }
    masked_rows = []
    non_finite = 0
    for row in rows:
        masked = list(row)
        for index, value in enumerate(masked):
            if isinstance(value, str):
                masked[index] = _MOBILE.sub(_mask_mobile, value)
            elif (isinstance(value, float) and not math.isfinite(value)) or (
                isinstance(value, Decimal) and not value.is_finite()
            ):
                masked[index] = None
                non_finite += 1
            elif (
                index in phone_columns
                and isinstance(value, int)
                and not isinstance(value, bool)
                and _MOBILE.fullmatch(str(value))
            ):
                masked[index] = _MOBILE.sub(_mask_mobile, str(value))
        masked_rows.append(tuple(masked))
    if non_finite:
        logger.warning(
            "Non-finite query values set to null", extra={"count": non_finite}
        )
    return masked_rows


def execute_registered_readonly_query(
    sql: str,
    parameters: dict,
    *,
    data_source: BusinessDataSource | None,
    timeout_ms: int = 10000,
):
    """执行代码仓库中登记的参数化只读查询，不接受外部 SQL。

    M3: like execute_readonly_sql, only the company's own source; never the
    platform's default business database (A11b).
    """
    connection = _connection_details(data_source)
    conn = psycopg.connect(
        host=connection["host"],
        port=connection["port"],
        dbname=connection["dbname"],
        user=connection["user"],
        password=connection["password"],
        options="-c default_transaction_read_only=on",
        connect_timeout=5,  # N-7: an unreachable business database fails fast
    )
    cur = conn.cursor()

    try:
        _begin_readonly_session(cur, connection["schema"], timeout_ms)
        cur.execute(psycopg_sql.SQL(cast(LiteralString, sql)), parameters)
        rows = cur.fetchall()
        description = cur.description
        columns = [desc[0] for desc in description] if description is not None else []
        logger.info(
            "Registered business query executed",
            extra={"row_count": len(rows), "timeout_ms": timeout_ms},
        )
        return columns, _mask_sensitive_rows(rows, columns)
    except Exception:
        logger.exception("Registered business query execution failed")
        raise
    finally:
        cur.close()
        conn.close()


def execute_readonly_sql(
    sql: str,
    allowed_tables: set[str],
    max_rows: int = 1000,
    timeout_ms: int = 10000,
    *,
    catalog: SnapshotCatalog | None = None,
    data_source: BusinessDataSource | None = None,
):
    """校验并执行只读SQL，返回 (列名列表, 行数据列表)"""
    validate_sql(sql, allowed_tables, catalog=catalog)
    # 如果用户没加 LIMIT，自动补一个。模型常会输出单个结尾分号，
    # 必须先移除它，否则会形成无效的 "...; LIMIT n"。
    sql = _apply_row_limit(sql, max_rows)

    connection = _connection_details(data_source)
    conn = psycopg.connect(
        host=connection["host"],
        port=connection["port"],
        dbname=connection["dbname"],
        user=connection["user"],
        password=connection["password"],
        options="-c default_transaction_read_only=on",
        connect_timeout=5,  # N-7: an unreachable business database fails fast
    )
    cur = conn.cursor()

    try:
        _begin_readonly_session(cur, connection["schema"], timeout_ms)
        cur.execute(psycopg_sql.SQL(cast(LiteralString, sql)))
        rows = cur.fetchall()
        description = cur.description
        columns = [desc[0] for desc in description] if description is not None else []

        logger.info(
            "SQL executed",
            extra={
                "sql": sql,
                "row_count": len(rows),
                "timeout_ms": timeout_ms,
            },
        )

        return columns, _mask_sensitive_rows(rows, columns)
    except Exception as e:
        logger.error(
            "SQL execution failed",
            extra={
                "sql": sql,
                "error": str(e),
            },
        )
        raise
    finally:
        cur.close()
        conn.close()


def _begin_readonly_session(cur, schema: str, timeout_ms: int) -> None:
    """Both execution paths open the session the same way: read-only, bounded, in the source's schema.

    Table names are never schema-qualified (sql_validator), so search_path alone
    decides whose `sales_orders` a query reads.  pg_catalog stays implicitly first.
    """
    cur.execute("SET TRANSACTION READ ONLY")
    cur.execute(
        psycopg_sql.SQL("SET statement_timeout = {}").format(
            psycopg_sql.Literal(timeout_ms)
        )
    )
    cur.execute(
        psycopg_sql.SQL("SET LOCAL search_path TO {}").format(
            psycopg_sql.Identifier(schema)
        )
    )


class _ConnectionDetails(TypedDict):
    host: str
    port: int
    dbname: str
    user: str
    password: str
    schema: str


def _connection_details(
    data_source: BusinessDataSource | None,
) -> _ConnectionDetails:
    """Resolve a tenant source without persisting or logging its password."""
    if data_source is None:
        # A11b: no silent fallback to the platform's default business database.
        raise ConnectionNotAllowed("no company data source for this query")

    if data_source.dialect != "postgresql":
        raise ValueError("当前数据源不是受支持的 PostgreSQL 数据库")
    details = resolve_connection(data_source)
    return {
        "host": details["host"],
        "port": details["port"],
        "dbname": details["dbname"],
        "user": details["user"],
        "password": details["password"],
        "schema": details["schema"],
    }
