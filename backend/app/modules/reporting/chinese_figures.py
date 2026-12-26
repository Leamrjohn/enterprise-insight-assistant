"""#380: amounts written in Chinese numerals (约三成客户) need a source like any other.

An extra check behind ``numeric_validation``: it reads its own sources and never adds
to the values that digits may match, so it can only refuse more.
"""

import re
from collections.abc import Iterable
from decimal import Decimal
from typing import NamedTuple

from app.modules.reporting.numeric_validation import (
    _COUNTS,
    _MAX_ROUNDING_ERROR,
    _RATIOS,
    _SAME_MEASURE,
    _candidates,
    _Number,
    _Source,
)
from app.modules.reporting.placeholders import _chinese_value, read_quantities

# What an answer counts off by itself (两个区域, 连续三个月) and the names of months and
# quarters (三月, 三季度) are no figures to look up; 三成, 两百家 and 三十天 are.
# shortcut: an invented "三家客户" still passes; check it once code can count what the
# answer lists.
_SELF_COUNTED = {_SAME_MEASURE.get(unit, unit) for unit in _COUNTS} | {
    *("年", "季", "月", "个月")
}
_SELF_COUNTED_MAX = 12
_LENGTHS = {"年", "季", "月", "个月", "周", "天", "工作日", "小时", "分钟", "秒"}
# 近两周, 未来三十天: the period looked at
_WINDOW = re.compile(r"(?:[近前后每这]|过去|未来|连续)$")
_ROUGHLY = re.compile(r"(?:约|近|接近|大概|平均)$")
_AT_MOST = re.compile(r"(?:不到|不足|不超过|低于|少于|小于|至多|最多)$")
_AT_LEAST = re.compile(r"(?:超过?|逾|高于|多于|大于|突破|至少)$")
_DIGITS = "一二三四五六七八九"
_LEEWAY = Decimal("1.5")


class _Figure(NamedTuple):
    text: str
    measure: str
    value: Decimal | None  # None: 几十万 has none, so it must be copied as written
    low: Decimal
    high: Decimal


def _amount(words: str) -> tuple[Decimal, str] | None:
    """Its value and unit; every share in percent."""
    if words == "一半":
        return Decimal(50), "%"
    if words in ("翻倍", "翻番"):
        return Decimal(1), "倍"
    whole, _, part = words.partition("分之")
    if part:
        whole = f"一{whole}" if whole[0] in "百千万" else whole
        divisor = _chinese_value(whole)
        # 九零亿 is no number: the reader makes it 0
        return (_chinese_value(part) * 100 / divisor, "%") if divisor else None
    found = read_quantities(words)
    if len(found) != 1 or found[0].value is None:
        return None
    value, unit = abs(found[0].value), found[0].unit
    if unit == "折" and value >= 10:  # 八五折
        value /= 10
    return value, "年" if unit == "年数" else _SAME_MEASURE.get(unit, unit)


def _figures(text: str) -> list[_Figure]:
    figures: list[_Figure] = []
    for item in read_quantities(text):
        words = item.text
        # numeric_validation reads digits; 几家, 半天 and 百分之几 give no amount.
        if re.search(r"[\da-z]|^几(?![十百千万亿])|^半|分之\.*$", words):
            continue
        # 三四成 is no 34; 三百多家, 两年半 and 三成五 lie between two round numbers.
        pair = words[:2].replace("两", "二") in _DIGITS
        bare = re.sub(r"[多余半]|(?<=[成折]).$", "", words)
        exact = _amount(words)
        amount = _amount(words[0] + words[2:]) if pair else exact or _amount(bare)
        if amount is None:
            figures.append(_Figure(words, "", None, Decimal(0), Decimal(0)))
            continue
        value, measure = amount
        before = text[: item.start].rstrip()
        after = text[item.end :].lstrip()
        if measure not in _RATIOS and (
            value == 1
            or (value == 2 and words[0] == "二")  # 二次确认, 二元结构
            or words == "三元"  # 三元材料
            or (measure in _SELF_COUNTED and value <= _SELF_COUNTED_MAX)
            or (measure in _LENGTHS and _WINDOW.search(before))
        ):
            continue
        if pair:
            figures.append(_Figure(words, "", None, value, value))
            continue
        low = high = value
        exponent = value.normalize().as_tuple().exponent
        step = Decimal(1).scaleb(int(exponent))  # 三百 speaks in hundreds
        if exact is None:
            high += step
        elif _AT_MOST.search(before) or after.startswith(("以下", "以内")):
            low /= _LEEWAY
        elif _AT_LEAST.search(before) or after.startswith("以上"):
            high *= _LEEWAY
        elif measure not in _LENGTHS or _ROUGHLY.search(before):
            # 三成 is said of 27% to 33%; elsewhere N-14's 5% holds.
            error = Decimal(3) if "成" in words else value * _MAX_ROUNDING_ERROR
            if "成" not in words and not re.match("[^百千]+分之", words):
                error = min(error, step / 2)
            low, high = value - error, value + error
        figures.append(_Figure(words, measure, value, low, high))
    return figures


def _in_percent(source: _Source) -> _Source:
    scale = {"成": Decimal(10), "‰": Decimal("0.1")}.get(source.measure)
    if scale is None:
        return source
    return source._replace(value=source.value * scale, percent=True, measure="%")


def unbacked_figures(
    text: str, sources: Iterable[_Source], source_texts: list[str]
) -> list[str]:
    """The amounts in Chinese numerals that no source gives, as they are written."""
    figures = _figures(text)
    if not figures:
        return []
    copied = {item.text for given in source_texts for item in read_quantities(given)}
    values = [_in_percent(source) for source in sources] + [
        _Source(item.value, item.measure == "%", item.measure, "")
        for given in source_texts
        for item in _figures(given)
        if item.value is not None
    ]

    def backed(figure: _Figure) -> bool:
        if figure.value is None or figure.text in copied:
            return figure.text in copied
        percent = figure.measure == "%"
        number = _Number(figure.value, Decimal(1), percent, "", figure.measure)
        candidates = _candidates(number, values)
        if figure.measure == "倍":  # 增长两倍 is 200%
            candidates += [item.value / 100 for item in values if item.percent]
        # 下降三成 may stand for -31%
        return any(figure.low <= abs(value) <= figure.high for value in candidates)

    return [figure.text for figure in figures if not backed(figure)]
