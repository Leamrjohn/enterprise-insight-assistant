"""Work out from the question which period a document must be valid in.

Code decides this, not the model: a wrong guess here would silently hand the
report a retired rule.  A question with no time reference asks about today.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

BUSINESS_TIMEZONE = timezone(timedelta(hours=8))
_MONTH = r"(\d{1,2}|十[一二]?|[一二三四五六七八九])"
_CHINESE_NUMBERS = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
}
# "2025年7-9月" is a month range, not 9 July; "2025年3月5家" names March, not a day.
_DAY = re.compile(
    r"(20\d{2})(?:[-/.](\d{1,2})[-/.](\d{1,2})(?!\d|\s*月)日?"
    r"|年(\d{1,2})月(\d{1,2})[日号])"
)
_QUARTER = re.compile(r"(20\d{2})\s*年?\s*(?:第?([一二三四1-4])季度|[Qq]([1-4]))")
_HALF = re.compile(r"(20\d{2})\s*年?\s*(上|下)半年")
# "2025年5家", "2025年十大客户" and "2025-2026年度" name no month.
_MONTH_OF_YEAR = re.compile(rf"(20\d{{2}})(?:年\s*{_MONTH}\s*月|[-/](\d{{1,2}})(?!\d))")
_YEAR = re.compile(r"(20\d{2})\s*(?:财年|年度?|版)")
_TO = r"\s*(?:至|到|-|~|—|－)\s*"
# 提前-2: one span ("2025年7-9月", "7月至9月"), or two months ("7月与8月").
_MONTH_RANGE_OF_YEAR = re.compile(rf"(20\d{{2}})年\s*{_MONTH}\s*月?{_TO}{_MONTH}\s*月")
_MONTH_PAIR_OF_YEAR = re.compile(
    rf"(20\d{{2}})年\s*{_MONTH}月\s*(?:与|和|及|以及|、)\s*{_MONTH}月"
)
# Without a year: the latest such period that has begun.
_QUARTER_NO_YEAR = re.compile(
    r"第([一二三四1-4])季度|(?<![A-Za-z\d\-])[Qq]([1-4])(?!\d)"
)
_MONTH_RANGE_NO_YEAR = re.compile(rf"(?<![\d年]){_MONTH}\s*月?{_TO}{_MONTH}\s*月")
# antigravity #2011: "去年Q1", "今年1-3月", "去年3月" take their year from the
# prefix, which they consume, so a leftover "去年" does not add a whole year.
_REL = r"(今年|去年|前年)"
_REL_QUARTER = re.compile(rf"{_REL}\s*(?:第?([一二三四1-4])季度|[Qq]([1-4]))")
_REL_HALF = re.compile(rf"{_REL}\s*(上|下)半年")
_REL_MONTH_RANGE = re.compile(rf"{_REL}\s*{_MONTH}\s*月?{_TO}{_MONTH}\s*月")
_REL_MONTH = re.compile(rf"{_REL}\s*{_MONTH}\s*月")
# "3月至今", "2023年以来", "年初至今": the period runs up to today.
_SINCE_WORDS = r"至今|以来|迄今|到现在|到目前为止"
_SINCE = re.compile(_SINCE_WORDS)
_MONTH_SINCE = re.compile(rf"(?<![\d年]){_MONTH}\s*月份?\s*(?={_SINCE_WORDS})")
_YEAR_START_SINCE = re.compile(rf"年初(?={_SINCE_WORDS})")
# Not "以上月度" or "线上月活".
_LAST_MONTH = re.compile(r"(?<![以线])上个?月(?![度报活均])")
_LAST_QUARTER = re.compile(r"(?<![以线])上个?季度")
_RELATIVE_YEARS = {"今年": 0, "去年": 1, "前年": 2}
_CURRENT = re.compile(r"现在|目前|当前|现行|最新|如今")
_ANY_VERSION = re.compile(r"旧版|老版|历史版本|历次|修订前|调整前|原规定|以前的")


@dataclass(frozen=True)
class ValidityWindow:
    start: date
    end: date

    def to_parameter(self) -> list[str]:
        return [self.start.isoformat(), self.end.isoformat()]

    @classmethod
    def from_parameter(cls, value: object) -> "ValidityWindow":
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError("validity window must be a [start, end] pair")
        start, end = date.fromisoformat(value[0]), date.fromisoformat(value[1])
        if start > end:
            raise ValueError("validity window starts after it ends")
        return cls(start, end)


def business_today() -> date:
    """Today on the company's calendar; validity dates are written in this zone."""
    return datetime.now(BUSINESS_TIMEZONE).date()


def _number(token: str) -> int:
    return _CHINESE_NUMBERS[token] if token in _CHINESE_NUMBERS else int(token)


def _months(year: int, first: int, last: int) -> tuple[date, date]:
    return (
        date(year, first, 1),
        date(year, last, calendar.monthrange(year, last)[1]),
    )


def explicit_periods(question: str, today: date) -> list[tuple[date, date]]:
    periods: list[tuple[date, date]] = []
    since = bool(_SINCE.search(question))

    def consume(pattern: re.Pattern, build) -> None:
        nonlocal question
        for match in pattern.finditer(question):
            try:
                built = build(match)
            except (ValueError, KeyError):  # 2024年13月 is not a date
                continue
            periods.extend(built if isinstance(built, list) else [built])
        question = pattern.sub(" ", question)

    def begun(first_month: int) -> int:
        return today.year if first_month <= today.month else today.year - 1

    def month_range(year: int | None, first: int, last: int) -> tuple[date, date]:
        if not 1 <= first <= last <= 12:
            raise ValueError("not a month range")
        return _months(begun(first) if year is None else year, first, last)

    def day(match: re.Match) -> tuple[date, date]:
        month, day = (match[2], match[3]) if match[2] else (match[4], match[5])
        value = date(int(match[1]), int(month), int(day))
        return value, value

    def quarter(match: re.Match) -> tuple[date, date]:
        index = _number(match[2] or match[3])
        return _months(int(match[1]), index * 3 - 2, index * 3)

    # Most specific first: each pattern removes what it matched.
    consume(_DAY, day)
    consume(
        _MONTH_RANGE_OF_YEAR,
        lambda m: month_range(int(m[1]), _number(m[2]), _number(m[3])),
    )
    consume(
        _MONTH_PAIR_OF_YEAR,
        lambda m: [
            _months(int(m[1]), _number(m[2]), _number(m[2])),
            _months(int(m[1]), _number(m[3]), _number(m[3])),
        ],
    )
    consume(_QUARTER, quarter)
    consume(
        _HALF,
        lambda m: _months(int(m[1]), *((1, 6) if m[2] == "上" else (7, 12))),
    )
    consume(
        _MONTH_OF_YEAR,
        lambda m: _months(int(m[1]), _number(m[2] or m[3]), _number(m[2] or m[3])),
    )
    consume(_YEAR, lambda m: _months(int(m[1]), 1, 12))

    def rel_year(word: str) -> int:
        return today.year - _RELATIVE_YEARS[word]

    consume(
        _REL_QUARTER,
        lambda m: _months(
            rel_year(m[1]), _number(m[2] or m[3]) * 3 - 2, _number(m[2] or m[3]) * 3
        ),
    )
    consume(
        _REL_HALF,
        lambda m: _months(rel_year(m[1]), *((1, 6) if m[2] == "上" else (7, 12))),
    )
    consume(
        _REL_MONTH_RANGE,
        lambda m: month_range(rel_year(m[1]), _number(m[2]), _number(m[3])),
    )
    consume(
        _REL_MONTH,
        lambda m: month_range(rel_year(m[1]), _number(m[2]), _number(m[2])),
    )
    consume(_MONTH_SINCE, lambda m: month_range(None, _number(m[1]), _number(m[1])))
    consume(_YEAR_START_SINCE, lambda _m: _months(today.year, 1, 1))
    previous = date(today.year, today.month, 1) - timedelta(days=1)
    consume(
        _LAST_MONTH, lambda _m: _months(previous.year, previous.month, previous.month)
    )
    quarter_start = date(today.year, (today.month - 1) // 3 * 3 + 1, 1)
    last_quarter_end = quarter_start - timedelta(days=1)
    consume(
        _LAST_QUARTER,
        lambda _m: _months(
            last_quarter_end.year, last_quarter_end.month - 2, last_quarter_end.month
        ),
    )
    consume(
        _QUARTER_NO_YEAR,
        lambda m: month_range(
            None,
            _number(m[1] or m[2]) * 3 - 2,
            _number(m[1] or m[2]) * 3,
        ),
    )
    consume(
        _MONTH_RANGE_NO_YEAR,
        lambda m: month_range(None, _number(m[1]), _number(m[2])),
    )
    for word, years_ago in _RELATIVE_YEARS.items():
        if word in question:
            periods.append(_months(today.year - years_ago, 1, 12))
    if since and periods:
        # One span from the earliest start up to today.
        # A future start (a typo like "2027年3月至今") keeps its own end, so the
        # window never starts after it ends.
        periods = [
            (
                min(start for start, _end in periods),
                max(today, *(end for _start, end in periods)),
            )
        ]
    return periods


def resolve_validity_window(question: str, today: date) -> ValidityWindow:
    """The period to keep documents for, widened rather than guessed when unclear."""
    return window_around(explicit_periods(question, today), question, today)


def window_around(
    periods: list[tuple[date, date]], question: str, today: date
) -> ValidityWindow:
    """The window for periods already read; the question's words only widen it."""
    if _ANY_VERSION.search(question):
        return ValidityWindow(date.min, today)
    if not periods:
        return ValidityWindow(today, today)
    start = min(period[0] for period in periods)
    end = max(period[1] for period in periods)
    if _CURRENT.search(question):
        start, end = min(start, today), max(end, today)
    return ValidityWindow(start, end)
