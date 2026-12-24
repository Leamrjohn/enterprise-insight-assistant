"""#247: a period the user asked about is no business figure when the answer repeats it.

It is taken out of the text before the numbers are checked, never added to the values
that check accepts: 2025 as a value would vouch for "2025 笔".  The user's word alone
is not enough: a query must have covered exactly that period, or a cited passage must
name that month.  Otherwise a figure of 2024 could be published as one of 2025.
"""

import re
from datetime import date, timedelta

import sqlglot
from app.modules.analysis.metrics.metric_validation import (
    _only_time_column,
    _select_table_aliases,
)
from app.modules.knowledge.rag.validity import explicit_periods
from sqlglot import exp
from sqlglot.errors import SqlglotError

Period = tuple[date, date]  # first and last day

_DIGITS = r"\d零〇一二三四五六七八九十廿卅两"
_PERIOD = re.compile(
    r"(?<![\d.,A-Za-z_-])20\d{2}\s*年"
    r"(?:\s*\d{1,2}\s*月份?(?:\s*\d{1,2}\s*[日号])?"
    r"|\s*第?[一二三四]季度|[上下]半年)?"
)
# A deadline, a start or a finer date says something else than the period asked about.
_BEFORE = re.compile(
    r"(?:截[至止]|[自至为是]|(?<!提)到|(?<![关对由至])于|最迟|最晚|日期?|期|时间)"
    r"[:：]?\s*$"
)
_AFTER = re.compile(
    rf"\s*(?:$|[^\w，,、]|[{_DIGITS}第季份上中下年月底末初前后内止起至到截首尾头半腊Qq]"
    r"|[以之][前后来]|为止|开始|[生失]效|期满|届满|终止|结束|过期)"
    # "2025年7月，合同30日到期": a day without its month belongs to this period.
    rf"|[^。；;\n]*?(?<![月\s{_DIGITS}])\s*[{_DIGITS}]+\s*[日号]"
)
# "客服月度分析-2025-05" names a month, "2025-05-12" a day.  The number check reads
# the first hyphen as a minus sign.
_NAMED_MONTH = re.compile(r"(?<!\d)20\d{2}-(?:0[1-9]|1[0-2])(?![-\d])")


def _period(text: str) -> Period | None:
    # Every pattern above names its year, so today does not matter.
    found = explicit_periods(re.sub(r"\s", "", text), date.max)
    return found[0] if len(found) == 1 else None


def queried_period(sql: object, time_column: object) -> Period | None:
    """The first and last day a query kept, or None when that is open to doubt.

    Read only from a single SELECT that bounds the time column on both sides, with
    AND alone, and that tests no column of that name anywhere else.
    """
    if not isinstance(sql, str) or not isinstance(time_column, str):
        return None
    try:
        select = sqlglot.parse_one(sql, read="postgres")
    except SqlglotError:
        return None
    where = select.args.get("where")
    table, _, name = time_column.lower().rpartition(".")
    if (
        not isinstance(select, exp.Select)
        or where is None
        or len(list(select.find_all(exp.Select))) != 1
        or [item.name.lower() for item in select.find_all(exp.Table)].count(table) != 1
    ):
        return None
    aliases = _select_table_aliases(select)
    bounds = [
        part
        for part in _conjuncts(where.this)
        if _only_time_column(part, aliases, time_column)
    ]
    read = {id(column) for part in bounds for column in part.find_all(exp.Column)}
    if any(
        column.name.lower() == name
        and id(column) not in read
        and column.find_ancestor(
            exp.Where, exp.Join, exp.Having, exp.Case, exp.Filter, exp.Predicate
        )
        for column in select.find_all(exp.Column)
    ):
        return None
    starts: list[date] = []
    ends: list[date] = []
    try:
        for part in bounds:
            if isinstance(part, exp.Between):
                starts.append(_day(part.args["low"]))
                ends.append(_day(part.args["high"]))
            elif isinstance(part, exp.GTE):
                starts.append(_day(part.expression))
            elif isinstance(part, exp.LTE):
                ends.append(_day(part.expression))
            elif isinstance(part, exp.LT):
                ends.append(_day(part.expression) - timedelta(days=1))
            elif isinstance(part, exp.EQ):
                starts.append(_day(part.expression))
                ends.append(_day(part.expression))
            else:
                return None
    except ValueError:  # not a whole day
        return None
    return (starts[0], ends[0]) if len(starts) == len(ends) == 1 else None


def _conjuncts(node: exp.Expression) -> list[exp.Expression]:
    node = node.unnest()
    if isinstance(node, exp.And):
        return [*_conjuncts(node.left), *_conjuncts(node.right)]
    return [node]


def _day(node: exp.Expression) -> date:
    literal = node.find(exp.Literal)
    return date.fromisoformat(literal.this if literal is not None else "")


def without_asked_periods(
    answer: str, asked: str, data_result: dict | None, documents: list[str]
) -> tuple[str, list[str]]:
    """Answer and passages without the periods the user named and the evidence covers.

    A month a passage names goes from both: its "05" must not vouch for "5 张".
    """
    named = {_period(match[0]) for match in _PERIOD.finditer(asked)} - {None}
    backed = {
        queried_period(
            evidence.get("sql"),
            (evidence.get("metric_assessment") or {}).get("time_column"),
        )
        for evidence in (data_result or {}).get("evidence", [])
        if isinstance(evidence, dict)
    } | {_period(month) for text in documents for month in _NAMED_MONTH.findall(text)}
    allowed = named & backed

    def replace(match: re.Match[str]) -> str:
        start, end = match.span()
        if (
            _period(match[0]) not in allowed
            or _BEFORE.search(answer[max(0, start - 12) : start])
            or _AFTER.match(answer, end)
        ):
            return match[0]
        return "期间"  # not blank: what stands on both sides must not join up

    return _PERIOD.sub(replace, answer), [
        _NAMED_MONTH.sub(
            lambda month: "期间" if _period(month[0]) in allowed else month[0], text
        )
        for text in documents
    ]
