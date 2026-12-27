"""#340: a figure in one row of a query result may not be told of another row's object.

An extra check beside ``numeric_validation``: it only refuses, never vouches.  It
looks at clauses that name an object as a cell does (华东销售额为 120).  Only a clear
conflict counts: rows of other objects hold the figure and nothing else does.
"""

import re
from collections import defaultdict

from app.modules.analysis.metrics.facts import fact_labels
from app.modules.reporting.chinese_figures import told_as_falls
from app.modules.reporting.citation_patterns import CITATION_PATTERN
from app.modules.reporting.numeric_validation import (
    _display_matches_source,
    _Number,
    _read_numbers,
    _Source,
    _source_values,
)
from app.modules.reporting.placeholders import _PLAIN_NUMBER
from app.modules.reporting.schemas import DataEvidence

# Columns that name who or what a row is about.  Not a stage, a status, a period or a
# metric: "1000 条线索带来 80 笔订单" names one row of a funnel and means two.
# shortcut: a word list, none can be complete; an unlisted column is not checked.
_OBJECT_COLUMN = re.compile(
    r"(?:(?:区域|地区|大区|省份?|城市|客户|供应商|产品|商品|部门|团队|门店|仓库"
    r"|销售代表|客户经理|负责人|员工)(?:名称?|姓名|代码|编码|编号)?"
    r"|(?:产品|费用)?类别|品类|品牌"
    r"|(?:.*_)?(?:region|province|city|customer|supplier|product|sku|category|brand"
    r"|sales_rep|employee|department|team|store|warehouse)(?:_(?:name|code|id))?)"
    r"(?:（.*）)?",
    re.IGNORECASE,
)
_CLAUSE = re.compile(r"[，。；！？;!?\n]|,(?!\d)")
_NAME = re.compile(r"[A-Za-z\u4e00-\u9fff].*[A-Za-z\u4e00-\u9fff]", re.DOTALL)
# When, not how much; a period told of the wrong object stays with #340.
_DATE = re.compile(
    r"(?<![\d.,])(?:20\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?(?!\d)"
    r"|(?:20\d{2}|\d{1,2})\s*(?:年|月份?|[日号]|季度?)"
    r"|20\d{2}(?![\d.,%]|\s*[十百千万亿]))"
    r"|(?<![A-Za-z])[A-Za-z]+[-_]?\d+"  # Q3, H1, CUST-0001
)
_TOTAL = re.compile(
    r"合计|汇总|[总小共]计|整体|总体|全[国部体]|(?i:\b(?:sub)?total\b|^all\b)"
)
# The clause also speaks of something it does not name: 高于第二名的 100.
# shortcut: a list of the usual words; a clause with one of them is not checked at
# all, so a longer list only lets more through.
_OTHERS = re.compile(
    r"(?<![同环占])比(?![例率重])|[高低多少大小优早晚]于|较|超|逾|不足|不到|不及"
    r"|领先|落后|差|相当|接近|持平|除|扣|去掉|加上|连同|包[括含]|在内|以外|之外"
    r"|不[含算计]|非|其[他它余中]|另|[各每均]|平均|合计|[总共]计|整体|总体|全[国部体]"
    r"|所有|第|排|最|前[\d一二三四五六七八九十]|目标|预算|计划|标准"
)
# 华东精密制造有限公司 is no 华东
_LONGER = r"(?![\u4e00-\u9fff]*?(?:公司|集团|[厂店院]|客户[A-Za-z0-9]))"
_SMALL = 12  # 3 项措施, 2 个原因: counts the answer makes itself
_MARK = 0xF0000  # private characters stand for the names found in a text


def misplaced_figures(
    text: str, evidences: list[DataEvidence], backing: list[str]
) -> list[str]:
    """Figures told of an object whose rows do not hold them, though another's do.

    ``backing``: passages and sentences code computed; what they say always stands.
    """
    vouching = [value for item in backing for value in _source_values(item)]
    results = [{"columns": item.columns, "rows": item.rows} for item in evidences]
    rows: list[tuple[dict[str, str], list[_Source]]] = []
    columns_of: dict[str, set[str]] = defaultdict(set)
    # Column names are read too, so that 退货数量 does not name the object 退货.
    headers: set[str] = set()
    for evidence in evidences:
        headers |= {*evidence.columns, *fact_labels(evidence)}
        for row in evidence.rows:
            if len(row) != len(evidence.columns):
                vouching += _source_values(row)
                continue
            names: dict[str, str] = {}
            figures: list[_Source] = []
            for column, cell in zip(evidence.columns, row):
                if _PLAIN_NUMBER.fullmatch(str(cell)):
                    figures += _source_values(cell, column=column)
                    continue
                vouching += _source_values(cell)  # a remark may speak of any object
                if (
                    isinstance(cell, str)
                    and _OBJECT_COLUMN.fullmatch(column)
                    and _NAME.search(_DATE.sub("", cell))
                ):
                    names[column] = cell.strip()
                    columns_of[cell.strip()].add(column)
            rows.append((names, figures))
    if not columns_of:
        return []
    known = sorted({*columns_of, *headers} - {""}, key=len, reverse=True)
    marks = {name: chr(_MARK + index) for index, name in enumerate(known)}
    objects = {marks[name]: name for name in columns_of}
    pattern = re.compile(
        "|".join(
            (r"(?<![A-Za-z0-9])" if re.match("[A-Za-z0-9]", name) else "")
            + re.escape(name)
            + (r"(?![A-Za-z0-9])" if re.search("[A-Za-z0-9]$", name) else "")
            + (_LONGER if name in columns_of else "")
            for name in known
        )
    )
    plain = re.sub(r"[\U000F0000-\U0010FFFF]", " ", CITATION_PATTERN.sub("", text))
    missing: list[str] = []
    for clause in _CLAUSE.split(pattern.sub(lambda found: marks[found[0]], plain)):
        named = {objects[char] for char in clause if char in objects}
        if not named or _OTHERS.search(clause):
            continue
        numbers = [
            number
            for number in _read_numbers(_DATE.sub(" ", clause))
            if not _counts_itself(number)
        ]
        if not numbers:
            continue
        others: list[_Source] = []
        own = list(vouching)
        for names, figures in rows:
            if _of_another(named, names, columns_of):
                others += figures
            else:
                own += figures
        own += [source._replace(value=-source.value) for source in own]
        # validate_numbers takes -31.2 for 下降31.2% (#436), whoever's row it is in
        others += told_as_falls(others, results)
        # Beside a figure of its own, another may belong to something left unnamed.
        if any(_display_matches_source(number, own) for number in numbers):
            continue
        missing += [
            f"答案把 {number.shown}{'%' if number.percent else ''}{number.unit}"
            f" 说成 {'、'.join(sorted(named))} 的数值，但它只出现在其他对象的行里"
            for number in numbers
            if _display_matches_source(number, others)
        ]
    return missing


def _counts_itself(number: _Number) -> bool:
    return (
        not number.percent
        and not number.unit
        and number.shown == number.shown.to_integral_value()
        and abs(number.shown) <= _SMALL
    )


def _of_another(
    named: set[str], names: dict[str, str], columns_of: dict[str, set[str]]
) -> bool:
    """The row names something else in a column that holds one of these objects."""
    if any(
        _TOTAL.search(cell) or name in cell or cell in name
        for name in named
        for cell in names.values()
    ):
        return False
    return any(
        column in columns_of[name] and cell.isascii() == name.isascii()
        for name in named
        for column, cell in names.items()
    )
