"""What code can see in a question before any model runs (B2c: recorded, not used).

These are word-level observations, not decisions. Plan rules (B2d) interpret them,
first in shadow mode, so a wrong word list costs nothing until a rule is enforced.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date

from app.modules.knowledge.rag.validity import explicit_periods

FACTS_VERSION = "facts/2"

# Precision over coverage: a missing word only leaves the Planner unchecked, a wrong
# one makes a rule overrule a correct plan. Matching is by substring, so no bare
# "比" (it hits 比例), no "因素" (factors are not a why-question), no "根据" (根据销售数据).
QUANTITY_WORDS: tuple[str, ...] = (
    "多少",
    "比例",
    "占比",
    "百分比",
    "合计",
    "总额",
    "平均",
    "几个",
    "几天",
)
DOCUMENT_WORDS: tuple[str, ...] = (
    "资料",
    "文档",
    "文件",
    "简报",
    "风险提示",
    "纪要",
    "手册",
    "制度",
)
COMPARISON_WORDS: tuple[str, ...] = (
    "比较",
    "对比",
    "相比",
    "相较",
    "环比",
    "同比",
    "差异",
    "比上月",
    "比去年",
)
CAUSAL_WORDS: tuple[str, ...] = ("为什么", "为何", "原因", "导致", "归因", "怎么会")
RELATIVE_PERIOD_WORDS: tuple[str, ...] = (
    "本月",
    "当月",
    "上月",
    "上个月",
    "本季度",
    "上季度",
    "今年",
    "本年",
    "去年",
    "前年",
    "本周",
    "上周",
    "今天",
    "昨天",
    "最近",
    "近期",
    "近一年",
    "近半年",
)

# Metrics kept in the business database. Document titles share words with them
# ("应收风险提示", "库存物流简报"), so only the specific metric names are listed.
METRIC_WORDS: tuple[str, ...] = (
    "销售额",
    "销量",
    "订单",
    "毛利",
    "回款额",
    "回款金额",
    "应收账款",
    "退货",
    "成本",
    "库存量",
    "库存金额",
)
VALUE_REQUEST_WORDS: tuple[str, ...] = ("请给出", "查询", "统计", "计算")

# "2025年7月与8月": the second month inherits the year stated for the first.
_FOLLOWING_MONTH = re.compile(
    r"(20\d{2})年(\d{1,2})月(?:与|和|及|以及|、|至|到|-)(\d{1,2})月"
)

_ALL_TIME = re.compile("有史以来|历史|累计|所有时间")
# What is still owed adds up every invoice unless the user names a period.
_BALANCE = re.compile("未收(?!货)|未回款|欠款|应收[^，。？,?]{0,4}余额")
_NOT_CURRENT = re.compile("逾期|账龄|截至|截止")
_NOW = re.compile("目前|当前|现在")
# Wider than the period parser, which misses "截至6月底" and "年初至今": a word too many
# only keeps today's check, a missing one would drop a limit the user asked for.
_TIME_HINT = re.compile(
    r"[年月日季周天今昨期近前后初末节]|[Qq][1-4]|截至|截止|以来|至今|上半|下半"
    r"|(?<![\d-])20\d{2}(?!\d)"
)


def mentions_time(text: str) -> bool:
    """Any sign of a time limit once the all-time words themselves are removed."""
    return _TIME_HINT.search(_ALL_TIME.sub("", text)) is not None


def limits_time(text: str) -> bool:
    """mentions_time, except that "目前" does not limit what a balance covers."""
    return mentions_time(_NOW.sub("", text) if _BALANCE.search(text) else text)


def asks_current_balance(text: str) -> bool:
    """What is still owed now; an overdue or past balance is another figure."""
    return _BALANCE.search(text) is not None and _NOT_CURRENT.search(text) is None


def asks_all_time(question: str) -> bool:
    """The user asks for the whole history, or for a balance, and hints at no period."""
    return (
        _ALL_TIME.search(question) is not None or _BALANCE.search(question) is not None
    ) and not limits_time(question)


@dataclass(frozen=True)
class QuestionFacts:
    periods: tuple[tuple[date, date], ...]
    period_is_relative: bool
    asks_quantity: bool
    wants_document: bool
    is_comparison: bool
    is_causal: bool
    # Mentioning a metric is not enough: "毛利压力有哪些因素" asks for documents.
    asks_business_metric: bool

    def event_details(self) -> dict:
        """Dates and flags only; the question text never enters the event."""
        return {
            "version": FACTS_VERSION,
            "periods": [
                [start.isoformat(), end.isoformat()] for start, end in self.periods
            ],
            "period_is_relative": self.period_is_relative,
            "asks_quantity": self.asks_quantity,
            "wants_document": self.wants_document,
            "is_comparison": self.is_comparison,
            "is_causal": self.is_causal,
            "asks_business_metric": self.asks_business_metric,
        }


def _mentions(question: str, words: tuple[str, ...]) -> bool:
    return any(word in question for word in words)


def _month(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _asks_business_metric(
    question: str, *, asks_quantity: bool, is_comparison: bool
) -> bool:
    # Both: a metric named, and its value wanted. A metric alone is often the topic.
    return _mentions(question, METRIC_WORDS) and (
        asks_quantity or is_comparison or _mentions(question, VALUE_REQUEST_WORDS)
    )


def extract_question_facts(question: str, today: date) -> QuestionFacts:
    periods = set(explicit_periods(question, today))
    for match in _FOLLOWING_MONTH.finditer(question):
        try:
            periods.add(_month(int(match[1]), int(match[3])))
        except ValueError:  # 2025年7月与13月 is not a month
            continue
    asks_quantity = _mentions(question, QUANTITY_WORDS)
    is_comparison = _mentions(question, COMPARISON_WORDS)
    return QuestionFacts(
        periods=tuple(sorted(periods)),
        period_is_relative=_mentions(question, RELATIVE_PERIOD_WORDS),
        asks_quantity=asks_quantity,
        wants_document=_mentions(question, DOCUMENT_WORDS),
        is_comparison=is_comparison,
        is_causal=_mentions(question, CAUSAL_WORDS),
        asks_business_metric=_asks_business_metric(
            question, asks_quantity=asks_quantity, is_comparison=is_comparison
        ),
    )
