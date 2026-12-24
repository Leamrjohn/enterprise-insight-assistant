"""安全的只读SQL执行器"""

import logging
import math
import re
from collections import Counter
from decimal import Decimal
from itertools import pairwise, zip_longest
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
from sqlglot import Token, TokenType, exp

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
    for trim in statement.find_all(exp.Trim):
        if trim.args.get("position") == "BOTH" and not trim.expression:
            trim.set("position", None)  # the default side, not written back
    # Compared before the cap is added: sqlglot cannot read "ROLLUP (a) LIMIT 5".
    written = statement.sql(dialect="postgres", comments=False)
    if not _reads_the_same(sql, written, statement):
        raise ValueError(
            "SQL 里有无法可靠执行的写法，请改用常见写法："
            "不用 $$ 或 E'' 字符串、数字下划线、INTERVAL 'P1M' 或 'ago'，"
            "date_trunc 的时区改写成 列 AT TIME ZONE '时区'，"
            "日期格式用大写（如 'IYYY-IW'），取余写成带括号的 (a % b)，"
            "加减日期用 + INTERVAL '1 day'"
        )

    limit = getattr(statement.args.get("limit"), "expression", None)
    if isinstance(limit, exp.Literal) and limit.is_int and int(limit.this) <= max_rows:
        return written
    return statement.limit(max_rows).sql(dialect="postgres", comments=False)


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
    except ValueError:
        return False
    return _without_round_casts(reread) == _without_round_casts(
        statement
    ) and not _anything_dropped(sql, written)


def _anything_dropped(sql: str, written: str) -> bool:
    """What the parser itself drops never reaches the tree.  The known cases have
    a rule each; counting what comes back is the net for the others."""
    tokens = sqlglot.tokenize(sql, read="postgres")
    if _known_loss(tokens):
        return True
    strings: Counter[str] = Counter()
    words: Counter[str] = Counter()
    for token, following in zip_longest(tokens, tokens[1:]):
        next_type = following.token_type if following else None
        if token.token_type is TokenType.STRING:
            strings[token.text.replace("'", "''")] += 1
        elif token.token_type is TokenType.IDENTIFIER or (
            # A function may be written back under another name: now() and so on.
            token.token_type in (TokenType.VAR, TokenType.NAME)
            and next_type is not TokenType.L_PAREN
        ):
            words.update(set(_WORD.findall(token.text.lower())) - _TYPE_WORDS)
    kept = Counter(_WORD.findall(written.lower()))
    return any(kept[word] < count for word, count in words.items()) or any(
        len(re.findall(_same_text(text), written)) < count
        for text, count in strings.items()
    )


def _known_loss(tokens: list[Token]) -> bool:
    for index, (token, following) in enumerate(pairwise(tokens)):
        if (
            # 1_000 is read as 1 AS _000.
            token.token_type is TokenType.NUMBER
            and following.token_type is TokenType.VAR
            and following.start == token.end + 1
        ) or (
            # INTERVAL 'P1M' becomes one minute, '1 week ago' one week ahead.
            token.token_type is TokenType.INTERVAL
            and following.token_type is TokenType.STRING
            and _LOSSY_INTERVAL.search(following.text)
        ):
            return True
        # The time zone of date_trunc('day', at, zone) is dropped.
        if (
            token.text.lower() == "date_trunc"
            and following.token_type is TokenType.L_PAREN
            and _argument_count(tokens[index + 2 :]) > 2
        ):
            return True
    return False


def _argument_count(tokens: list[Token]) -> int:
    """Arguments up to the bracket that closes a call opened just before."""
    depth = commas = 0
    for token in tokens:
        if token.token_type in (TokenType.L_PAREN, TokenType.L_BRACKET):
            depth += 1
        elif token.token_type in (TokenType.R_PAREN, TokenType.R_BRACKET):
            if depth == 0:
                break
            depth -= 1
        elif token.token_type is TokenType.COMMA and depth == 0:
            commas += 1
    return commas + 1


_LOSSY_INTERVAL = re.compile(r"^\s*[p@]|\bago\s*$", re.IGNORECASE)
# "timestamp without time zone" comes back as TIMESTAMP, "trim(both from x)" as TRIM(x).
_TYPE_WORDS = {"without", "zone", "both"}
_WORD = re.compile(r"\w+")


def _same_text(text: str) -> str:
    """Units and date formats may come back in capitals (yyyy as YYYY), but
    iyyy as iYYy means something else to PostgreSQL."""
    return re.sub(
        "[a-z]+", lambda run: f"(?:{run[0]}|{run[0].upper()})", re.escape(text)
    )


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
