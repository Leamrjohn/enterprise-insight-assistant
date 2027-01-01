"""#247: a period the user asked about is no business figure when the answer repeats it.

It is taken out of the text before the numbers are checked, never added to the values
that check accepts: 2025 as a value would vouch for "2025 笔".  The user's word alone
is not enough: a query must have covered exactly that period, or a cited passage must
name that month.  Otherwise a figure of 2024 could be published as one of 2025.

The same holds for a code such as CUST-0013: every query must be limited to it.  A
clause that only says the material lacks such a period or code may name it as well;
nothing backs that, so it is read from one form of words and refused in any other.
"""

import re
from collections.abc import Sequence
from datetime import date, timedelta

import sqlglot
from app.modules.analysis.metrics.metric_validation import (
    _only_time_column,
    _select_table_aliases,
)
from app.modules.analysis.metrics.unregistered import _TIME_COLUMNS, _conjuncts
from app.modules.knowledge.rag.validity import (
    _TO,
    business_today,
    explicit_periods,
)
from sqlglot import exp
from sqlglot.errors import SqlglotError

Period = tuple[date, date]  # first and last day

_DIGITS = r"\d零〇一二三四五六七八九十廿卅两"
_PERIOD = re.compile(
    r"(?<![\d.,A-Za-z_-])20\d{2}\s*年"
    rf"(?:\s*\d{{1,2}}\s*月?{_TO}\d{{1,2}}\s*月"
    r"|\s*\d{1,2}\s*月份?(?:\s*\d{1,2}\s*[日号])?"
    r"|\s*第?[一二三四]季度|[上下]半年)?"
    # "第一季度（1至3月）"
    rf"(?:\s*[（(]\s*\d{{1,2}}\s*月?{_TO}\d{{1,2}}\s*月\s*[）)])?"
)
# CUST-0013 or SKU-3-0028; not 组件028, YoY-150% or GMV-200万.
_CODE = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z]{2,}(?:-[A-Za-z0-9]+)*-\d{3,}"
    r"(?![A-Za-z0-9_%％‰-]|[.,]\d|\s*[十百千万亿兆])"
)
# "资料中未包含 CUST-0013、CUST-0014 的回款记录": what is missing follows the verb at
# once, and the first noun of this kind ends the clause, so nothing is told of it.
# shortcut: one form of words; an answer that words it otherwise is refused.
_NAMED = rf"(?:{_CODE.pattern}|{_PERIOD.pattern})"
_KIND = "(?:记录|数据|信息|资料|明细|评级)"
_ABSENT = re.compile(
    r"(?<=资料中|文档中|材料中|数据中|记录中)(?:未|没有)"
    r"(?:提供|包含|给出|列出|找到|提及) *(?:该(?:客户|供应商|产品))?"
    rf"{_NAMED}(?: *[、和与及] *{_NAMED})* *"
    rf"(?=(?:(?!{_KIND})[^\W_{_DIGITS}])*{_KIND}(?:[，,。；;！!？?\n]|$))"
)
# A deadline, a start or a finer date says something else than the period asked about.
# shortcut: a list of the usual words, none can be complete; a deadline or season in
# other words passes, as it does beside a year the evidence does show.
_BEFORE = re.compile(
    r"(?:截[至止]|[自至为是]|(?<!提)到|(?<![关对由至])于|最迟|最晚|日期?|期限?|时限|月份?|时间)"
    r"[:：]?\s*$"
)
_AFTER = re.compile(
    rf"\s*(?:$|[^\w，,、]|[{_DIGITS}第季份上中下年月底末初前后内止起至到截首尾头半元正腊春夏秋冬Qq]"
    r"|国庆|清明|端午|劳动节"
    # "2025年的第一季度", "2025年，一月份"
    rf"|[的，,、]\s*(?:第?[{_DIGITS}]+\s*(?:个?[季月]|[上中下]?旬|周)"
    rf"|[上中下头前后][半{_DIGITS}]*个?[年季旬月]|[元正冬腊]月|[春夏秋冬]|国庆|[Qq]\d)"
    r"|[^。；;，,、\n]*?(?:到期|期满|届满|截止|失效|终止|过期)"
    r"|[以之][前后来]|为止|开始|[生失]效|期满|届满|终止|结束|过期)"
    # "2025年7月，合同30日到期": a day without its month belongs to this period.
    rf"|[^。；;\n]*?(?<![月\s{_DIGITS}])\s*[{_DIGITS}]+\s*[日号]"
)
# "客服月度分析-2025-05" names a month, "2025-05-12" a day.  The number check reads
# the first hyphen as a minus sign.
_NAMED_MONTH = re.compile(r"(?<!\d)20\d{2}-(?:0[1-9]|1[0-2])(?![-\d])")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_START = re.compile(
    r"(?:20\d{2}\s*年|20\d{2}-\d{2}(?:-\d{2})?|\d{1,2}\s*月)(?:\s*\d{1,2}\s*月)?(?:\s*\d{1,2}\s*[日号])?起"
)
# shortcut: "24年" and "上周" are not matched; extend if such wording appears.
_OTHER = re.compile(
    r"(?<!\d)20[12]\d(?!\s*版)|二[〇零○]|\d\s*月|(?<!个)[一二三四五六七八九十]\s*月"
    r"|季度|[上下]半年|(?<![A-Za-z])[QqHh][1-4](?![A-Za-z0-9])"
    r"|[去今前本上当明]年|[上本当]个?月"
)


def _parse_iso_date(value: object) -> date | None:
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _evidence_covers_period(evidence: object, period: Period, today: date) -> bool:
    if not isinstance(evidence, dict):
        return False
    if "effective_from" not in evidence or "effective_to" not in evidence:
        return False
    starts = _parse_iso_date(evidence["effective_from"])
    if starts is None:
        return False
    raw_end = evidence["effective_to"]
    if raw_end is None:
        ends = today
    else:
        parsed_end = _parse_iso_date(raw_end)
        if parsed_end is None:
            return False
        ends = min(parsed_end, today)
    return starts <= ends and starts <= period[0] and period[1] <= ends


def _has_other_period(text: str) -> bool:
    return _OTHER.search(_START.sub(" ", text)) is not None


def _period(text: str) -> Period | None:
    text = re.sub(r"\s", "", text)
    # A range in brackets is of the same year, and has to say the same period.
    text = re.sub(r"[（(]", f" {text[:5]}", text)
    # Every pattern above names its year, so today does not matter.
    found = set(explicit_periods(text, date.max))
    return found.pop() if len(found) == 1 else None


def queried_period(sql: object, time_column: object) -> Period | None:
    """The first and last day a query kept, or None when that is open to doubt.

    Read only from a single SELECT that bounds the time column on both sides, with
    AND alone, and that uses the column nowhere else: grouped by month, a row is no
    figure of the year.
    """
    if not isinstance(sql, str) or not isinstance(time_column, str):
        return None
    try:
        select = sqlglot.parse_one(sql, read="postgres")
    except SqlglotError:
        return None
    table, _, name = time_column.lower().rpartition(".")
    tables = [item.name.lower() for item in select.find_all(exp.Table)]
    if (
        not isinstance(select, exp.Select)
        or len(list(select.find_all(exp.Select))) != 1
        or tables.count(table) != 1
        # USING and NATURAL compare the column without naming it as one.
        or any(
            join.args.get("using") or join.args.get("method")
            for join in select.find_all(exp.Join)
        )
    ):
        return None
    aliases = _select_table_aliases(select)
    bounds = [
        part
        for part in _conjuncts(select.args.get("where"))
        if _only_time_column(part, aliases, time_column)
    ]
    read = {id(column) for part in bounds for column in part.find_all(exp.Column)}
    # o::text holds the whole row, its date too.
    hidden = {name, *tables, *(alias.lower() for alias in aliases)}
    if any(
        column.name.lower() in hidden and id(column) not in read
        for column in select.find_all(exp.Column)
    ) or not _shows_only_dated_figures(select, aliases, time_column.lower()):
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


def _queried_codes(sql: object) -> set[str]:
    """The codes a single plain SELECT is limited to, each with an = of its own."""
    if not isinstance(sql, str):
        return set()
    try:
        select = sqlglot.parse_one(sql, read="postgres")
    except SqlglotError:
        return set()
    if (
        not isinstance(select, exp.Select)
        or len(list(select.find_all(exp.Select))) != 1
    ):
        return set()
    return {
        part.expression.name.upper()
        for part in _conjuncts(select.args.get("where"))
        if isinstance(part, exp.EQ)
        and isinstance(part.this, exp.Column)
        and isinstance(part.expression, exp.Literal)
    }


def _shows_only_dated_figures(
    select: exp.Select, aliases: dict[str, str], time_column: str
) -> bool:
    """Every figure shown belongs to the time column, not to a joined table's own dates.

    An aggregate must read tables the catalog counts by that column; a plain column
    may also come from a table without one, such as a customer's name.
    """
    # FROM (a JOIN b) hides it one level down
    joined = select.find(exp.Join) is not None
    for shown in select.expressions:
        if any(
            not isinstance(star.parent, exp.Count) for star in shown.find_all(exp.Star)
        ):
            return False
        if joined and any(
            aggregate.find(exp.Column) is None
            for aggregate in shown.find_all(exp.AggFunc)
        ):
            return False  # COUNT(*) counts the joined rows
        for column in shown.find_all(exp.Column) if joined else ():
            table = aliases.get(column.table, "").lower()
            other = None if column.find_ancestor(exp.AggFunc) else time_column
            if not table or _TIME_COLUMNS.get(table, other) != time_column:
                return False
    return True


def _day(node: exp.Expression) -> date:
    return date.fromisoformat(next(node.find_all(exp.Literal)).this)


def _named_periods(asked: str) -> set[Period]:
    return {
        period
        for match in _PERIOD.finditer(asked)
        if (period := _period(match[0])) is not None
    }


def without_asked_codes(answer: str, asked: str, data_result: dict | None) -> str:
    """The answer without the codes the user named and every query is limited to.

    What it says the material lacks goes as well, periods included.  A passage that
    names a code backs it already.
    """
    named = _named_periods(asked)
    codes = {match[0].upper() for match in _CODE.finditer(asked)}

    def without_codes(text: str, backed: set[str]) -> str:
        return _CODE.sub(
            lambda match: "编号" if match[0].upper() in backed else match[0], text
        )

    def without_absent(match: re.Match[str]) -> str:
        # GMV-500 or DAU-3000 may be an amount; 0013 is none.
        plain = {code for code in codes if code.rpartition("-")[2].startswith("0")}
        return _PERIOD.sub(
            lambda period: "期间" if _period(period[0]) in named else period[0],
            without_codes(match[0], plain),
        )

    answer = _ABSENT.sub(without_absent, answer)
    evidences = (data_result or {}).get("evidence") or []
    if not evidences:
        return answer
    return without_codes(
        answer,
        codes.intersection(
            *(
                _queried_codes(item.get("sql") if isinstance(item, dict) else None)
                for item in evidences
            )
        ),
    )


def without_asked_periods(
    answer: str,
    asked: str,
    data_result: dict | None,
    documents: list[str],
    *,
    knowledge_evidences: Sequence[object] | None = None,
    today: date | None = None,
) -> tuple[str, list[str]]:
    """Answer and passages without the periods the user named and the evidence covers.

    A month a passage names goes from both: its "05" must not vouch for "5 张".
    """
    named = _named_periods(asked)
    data_evidences = (data_result or {}).get("evidence") or []
    backed = {
        queried_period(
            evidence.get("sql"),
            (evidence.get("metric_assessment") or {}).get("time_column"),
        )
        for evidence in data_evidences
        if isinstance(evidence, dict)
    } | {_period(month) for text in documents for month in _NAMED_MONTH.findall(text)}
    allowed = named & backed
    evidences = list(knowledge_evidences or ())
    if (
        not data_evidences
        and evidences
        and not any(_has_other_period(text) for text in documents)
    ):
        resolved_today = business_today() if today is None else today
        allowed |= {
            period
            for period in named
            if all(
                _evidence_covers_period(evidence, period, resolved_today)
                for evidence in evidences
            )
        }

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
