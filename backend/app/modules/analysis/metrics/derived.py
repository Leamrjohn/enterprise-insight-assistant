"""W2-3: differences, extremes and shares computed by code from one whole result.

Written only when the SQL shows what the numbers are: one plain SELECT grouped by
the one column it displays, beside bare SUM, COUNT or AVG columns.  Anything else
derives nothing, because a wrong derived number would be published as a fact.
"""

import re
from calendar import monthrange
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

# Each of these, at any depth, means the rows may be only part of the groups, or
# (CASE) a column only part of each group.
_PARTIAL = (
    *(exp.Limit, exp.Fetch, exp.Offset, exp.Having),
    *(exp.Window, exp.Distinct, exp.Case),
)
# All a condition may be made of when months are compared: other functions and
# operators (now(), interval, OR, NOT) could cut a month short unseen.
_PLAIN_CONDITION = (
    *(exp.Where, exp.Join, exp.And, exp.Paren, exp.EQ, exp.In, exp.GTE, exp.LT),
    *(exp.LTE, exp.Between, exp.Column, exp.Identifier, exp.Literal, exp.Cast),
    *(exp.DataType, exp.Table, exp.TableAlias),
)
_WRAPPERS = (exp.Alias, exp.Paren, exp.Round, exp.Coalesce, exp.Cast)
_MONTH = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_CENT = Decimal("0.01")


def derive_statements(
    sql: str | None,
    columns: list[str],
    labels: list[str],
    rows: list[list[object]],
    *,
    today: date,
) -> list[str]:
    """What code can state about a whole result; [] whenever that is unclear."""
    if len(rows) < 2:
        return []
    try:
        query = sqlglot.parse_one(sql or "", read="postgres")
    except SqlglotError:
        return []
    group = query.args.get("group")
    if (
        not isinstance(query, exp.Select)
        or len(list(query.find_all(exp.Select))) != 1
        or query.find(*_PARTIAL)
        or group is None
        or len(group.expressions) != 1
        or any(value for key, value in group.args.items() if key != "expressions")
        or len(query.expressions) != len(columns)
    ):
        return []
    key = _displayed_group(query, group.expressions[0])
    if key is None or any(row[key] is None for row in rows):
        return []
    names = [str(row[key]) for row in rows]
    months = _months(query.expressions[key], names)
    if months is None and any(re.match(r"\d{4}", name) for name in names):
        return []  # days, quarters and years: neither a category nor a month
    if months is not None and not _whole_months(query, max(months), today):
        return []
    statements: list[str] = []
    for index, projection in enumerate(query.expressions):
        aggregate = _bare(projection)
        if index == key or not isinstance(aggregate, (exp.Sum, exp.Count, exp.Avg)):
            continue
        values = [_decimal(row[index]) for row in rows]
        known = [value for value in values if value is not None]
        if len(known) != len(values):
            continue
        if months is not None:
            statements += _changes(labels[index], dict(zip(months, known)))
            continue
        statements += _extremes(labels[index], names, known)
        if not isinstance(aggregate, exp.Avg):  # averages do not add up
            statements += _shares(labels[index], names, known)
    return statements


def _bare(expression: exp.Expression) -> exp.Expression:
    while isinstance(expression, _WRAPPERS):
        expression = expression.this
    return expression


def _displayed_group(query: exp.Select, grouped: exp.Expression) -> int | None:
    """The index of the displayed column the query groups by, if it shows one.

    GROUP BY id while showing name would list one name twice, so it does not count.
    """
    if isinstance(grouped, exp.Literal) and grouped.is_int:
        index = int(grouped.this) - 1
        return index if 0 <= index < len(query.expressions) else None
    for index, projection in enumerate(query.expressions):
        if projection.unalias() == grouped or (
            isinstance(projection, exp.Alias)
            and isinstance(grouped, exp.Column)
            and not grouped.table
            and grouped.name == projection.alias
        ):
            return index
    return None


def _months(displayed: exp.Expression, names: list[str]) -> list[str] | None:
    if all(_MONTH.fullmatch(name) for name in names):
        return names
    bare = _bare(displayed)
    truncated = isinstance(bare, (exp.DateTrunc, exp.TimestampTrunc))
    if (
        truncated
        and str(bare.args.get("unit") or "").strip("'").upper() == "MONTH"
        and all(re.match(r"\d{4}-\d{2}-01(?!\d)", name) for name in names)
    ):
        return [name[:7] for name in names]
    return None


def _whole_months(query: exp.Select, last: str, today: date) -> bool:
    """Whether every month in the result covers all its days.

    Data that arrives late cannot be seen from here; that needs a watermark.
    """
    year, month = int(last[:4]), int(last[5:7])
    if date(year, month, monthrange(year, month)[1]) >= today:
        return False
    conditions = [query.args.get("where"), *(query.args.get("joins") or [])]
    starts = False
    for condition in conditions:
        for node in condition.walk() if condition is not None else ():
            if not isinstance(node, _PLAIN_CONDITION):
                return False
            if not (isinstance(node, exp.Literal) and _DAY.match(str(node.this))):
                continue
            edge = _month_edge(node)
            if edge is None:
                return False
            starts = starts or edge == "start"
    return starts


def _month_edge(literal: exp.Literal) -> str | None:
    """ "start" or "end" when this date bounds whole months, None when it cuts one."""
    if not _DAY.fullmatch(literal.this):
        return None
    try:
        day = date.fromisoformat(literal.this)
    except ValueError:
        return None
    node: exp.Expression = literal
    while isinstance(node.parent, (exp.Cast, exp.Paren)):
        node = node.parent
    first = day.day == 1
    last = day.day == monthrange(day.year, day.month)[1]
    parent, side = node.parent, node.arg_key
    if first and (
        (isinstance(parent, exp.GTE) and side == "expression")
        or (isinstance(parent, exp.Between) and side == "low")
    ):
        return "start"
    if (first and isinstance(parent, exp.LT) and side == "expression") or (
        last
        and (
            (isinstance(parent, exp.LTE) and side == "expression")
            or (isinstance(parent, exp.Between) and side == "high")
        )
    ):
        return "end"
    return None


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _percent(part: Decimal, whole: Decimal) -> str:
    return f"{(part / whole * 100).quantize(_CENT, rounding=ROUND_HALF_UP)}%"


def _changes(label: str, by_month: dict[str, Decimal]) -> list[str]:
    """The last month against the one listed before it and against the first."""
    ordered = sorted(by_month)
    last = ordered[-1]
    statements = []
    for earlier in dict.fromkeys((ordered[-2], ordered[0])):
        before, after = by_month[earlier], by_month[last]
        if after == before:
            statements.append(f"{label}：{last} 与 {earlier} 持平。")
            continue
        grew = after > before
        text = f"{label}：{last} 比 {earlier} {'增加' if grew else '减少'} {abs(after - before):f}"
        if before > 0 and after >= 0:
            text += f"，{'增幅' if grew else '降幅'} {_percent(abs(after - before), before)}"
        statements.append(f"{text}。")
    return statements


def _extremes(label: str, names: list[str], values: list[Decimal]) -> list[str]:
    parts = []
    for word, value in (("最高", max(values)), ("最低", min(values))):
        if values.count(value) == 1:
            parts.append(f"{word}的是{names[values.index(value)]}（{value:f}）")
    return [f"所列各项中，{label}{'，'.join(parts)}。"] if parts else []


def _shares(label: str, names: list[str], values: list[Decimal]) -> list[str]:
    total = sum(values, Decimal(0))
    if min(values) < 0 or total <= 0:
        return []
    shares = "，".join(
        f"{name} {_percent(value, total)}" for name, value in zip(names, values)
    )
    return [f"占所列各项{label}合计（{total:f}）的比例：{shares}。"]
