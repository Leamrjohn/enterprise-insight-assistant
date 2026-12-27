"""W2-3: differences, extremes and shares computed by code from one whole result.

Written only when the SQL shows what the numbers are: one plain SELECT grouped by
the one thing it displays, a column or the month of a date column, beside bare SUM,
COUNT or AVG columns.  Everything here lists what is accepted; anything else derives
nothing, because a wrong derived number would be published as a fact.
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
    *(exp.Window, exp.Distinct, exp.Case, exp.TableSample),
)
# All a condition may be made of when months are compared: other functions and
# operators (now(), interval, OR, NOT) could cut a month short unseen.
_PLAIN_CONDITION = (
    *(exp.Where, exp.Join, exp.And, exp.Paren, exp.EQ, exp.In, exp.GTE, exp.LT),
    *(exp.LTE, exp.Between, exp.Column, exp.Identifier, exp.Literal, exp.Cast),
    *(exp.DataType, exp.Table, exp.TableAlias),
)
_BOUNDS = (exp.GTE, exp.LT, exp.LTE, exp.Between)
_MONTH = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_LIKE_A_DATE = re.compile(r"\d{4}\D?\d{2}")
_CENT = Decimal("0.01")
NO_RECORDS = "没有符合条件的记录"


def derive_statements(
    sql: str | None,
    columns: list[str],
    labels: list[str],
    rows: list[list[object]],
    *,
    today: date,
) -> list[str]:
    """What code can state about a whole result; [] whenever that is unclear."""
    if not rows:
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
    if len(set(names)) != len(names):
        return []  # grouped by something finer than what is shown
    shown = query.expressions[key].unalias()
    months: list[str] | None = None
    statements: list[str] = []
    if not isinstance(shown, exp.Column):
        date_column = _month_of(shown)
        months = [name[:7] for name in names]
        if date_column is None or not all(map(_MONTH.fullmatch, months)):
            return []
        covered = _months_covered(query, date_column, max(months), today)
        if not covered:
            return []
        # GROUP BY lists no month without records.  The question may be about that
        # month, so the others are not compared in its place (#444).
        missing = [month for month in covered if month not in months]
        if missing:
            listed = "、".join(missing[:12]) + (" 等月份" if missing[12:] else "")
            absent = f"{listed} {NO_RECORDS}（也可能是数据还没录入）"
            return [f"查询范围内，{absent}，所以不计算月份之间的变化。"]
    if len(rows) < 2:
        return []
    if months is None and any(
        _decimal(name) is not None or _LIKE_A_DATE.match(name) for name in names
    ):
        return []  # days, quarters, month numbers: a period, not a category
    for index, projection in enumerate(query.expressions):
        aggregate = _bare_aggregate(projection)
        if index == key or aggregate is None:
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


def _bare_aggregate(expression: exp.Expression) -> exp.Expression | None:
    """The SUM, COUNT or AVG a column shows as it is, or None.

    Rounding to whole numbers or thousands would make the differences wrong.
    """
    node = expression.unalias()
    while True:
        if isinstance(node, (exp.Sum, exp.Count, exp.Avg)):
            return node
        if isinstance(node, exp.Round):
            digits = node.args.get("decimals")
            if not (isinstance(digits, exp.Literal) and digits.name in {"2", "3", "4"}):
                return None
        elif isinstance(node, exp.Coalesce):
            if [item.name for item in node.expressions] != ["0"]:
                return None
        elif isinstance(node, exp.Cast):
            if node.to.this != exp.DataType.Type.DECIMAL or node.to.expressions:
                return None
        elif not isinstance(node, exp.Paren):
            return None
        node = node.this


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


def _month_of(shown: exp.Expression) -> exp.Column | None:
    """The date column whose month is shown: to_char 'YYYY-MM' or date_trunc."""
    node = shown.this if isinstance(shown, exp.Cast) else shown
    if isinstance(node, exp.TimeToStr):
        # Not IYYY-IW, which also looks like 2025-09 but counts weeks.
        if node.args["format"].name != "%Y-%m":
            return None
    elif isinstance(node, (exp.DateTrunc, exp.TimestampTrunc)):
        if node.args["unit"].name.upper() != "MONTH":
            return None
    else:
        return None
    return node.this if isinstance(node.this, exp.Column) else None


def _months_covered(
    query: exp.Select, column: exp.Column, last: str, today: date
) -> list[str]:
    """The months the conditions cover: to the current one, or the last one listed.

    [] if a month in the result may be cut short.  Data that arrives late cannot be
    seen from here; that needs a watermark.
    """
    this_month = today.year * 12 + today.month - 1
    if _month_number(last) >= this_month:
        return []
    starts: list[int] = []
    ends: list[int] = []  # the first month no longer covered
    for condition in (query.args.get("where"), *query.find_all(exp.Join)):
        for node in condition.walk() if condition is not None else ():
            if not isinstance(node, _PLAIN_CONDITION):
                return []
            if isinstance(node, _BOUNDS):
                if not _bounds_whole_months(node, column):
                    return []
                edges = [
                    _month_number(edge.name)
                    for edge in node.find_all(exp.Literal)
                    if _DAY.fullmatch(edge.name)
                ]
                if isinstance(node, (exp.GTE, exp.Between)):
                    starts.append(min(edges))
                if not isinstance(node, exp.GTE):
                    ends.append(max(edges) + (not isinstance(node, exp.LT)))
            elif isinstance(node, (exp.EQ, exp.In)):
                # Single days picked out, however they are written.
                if column in node.find_all(exp.Column):
                    return []
            elif (
                isinstance(node, exp.Literal)
                and _LIKE_A_DATE.match(node.name)
                and node.find_ancestor(*_BOUNDS) is None
            ):
                return []
    if not starts:
        return []
    end = min(*ends, this_month + 1) if ends else _month_number(last) + 1
    return [f"{n // 12}-{n % 12 + 1:02d}" for n in range(max(starts), end)]


def _month_number(text: str) -> int:
    return int(text[:4]) * 12 + int(text[5:7]) - 1


def _bounds_whole_months(node: exp.Expression, column: exp.Column) -> bool:
    """Whether this comparison bounds the shown column at the edge of a month."""
    if node.this != column:
        return False
    if isinstance(node, exp.Between):
        return _is_month_edge(node.args["low"], first=True) and _is_month_edge(
            node.args["high"], first=False
        )
    return _is_month_edge(node.expression, first=not isinstance(node, exp.LTE))


def _is_month_edge(node: exp.Expression, *, first: bool) -> bool:
    while isinstance(node, (exp.Cast, exp.Paren)):
        node = node.this
    if not (isinstance(node, exp.Literal) and _DAY.fullmatch(node.name)):
        return False
    try:
        day = date.fromisoformat(node.name)
    except ValueError:
        return False
    return day.day == (1 if first else monthrange(day.year, day.month)[1])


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
            statements.append(f"{label}：{last} 与 {earlier} 相同。")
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
