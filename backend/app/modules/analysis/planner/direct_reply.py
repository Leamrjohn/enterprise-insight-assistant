"""W3-4 (decision 52): a direct reply states no business figure, since nothing
was looked up for it.

Code decides, without a model: whatever still reads as an amount once dates,
codes and fixed phrases are taken out.  shortcut: a conclusion without a figure
("华东在下降") passes; telling those apart needs a model's judgment.
"""

import re

from app.modules.knowledge.rag.support import split_sentences
from app.modules.reporting.placeholders import LIST_MARK, read_quantities

_CN = "一二两三四五六七八九十"
_NOT_A_FIGURE = re.compile(
    # 2025年8月5日, 8月, 2025年, 2025-08; a lone 45日 says how long
    r"(?:\d{4}\s*年)?\s*(?<!\d)\d{1,2}\s*月(?:份|\s*\d{1,2}\s*[日号])?"
    r"|(?<!\d)\d{4}\s*年|(?<!\d)\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?(?!\d)"
    rf"|第?[1-4{_CN[:5]}]\s*季度|(?<![A-Za-z0-9])[Qq][1-4](?!\d)"
    # 近30天, not 接近30天
    rf"|(?:(?<![接将临靠附])近|过去)\s*[\d{_CN}]{{1,3}}\s*(?:天|日|周|年|个?季度|个?月)"
    # 前10名 and 前10的, not 目前10名 or 前30%的
    rf"|(?<![目此之以先提当])前\s*[\d{_CN}]{{1,3}}\s*(?:[名位大]|(?=的))"
    r"|(?<![A-Za-z])[Tt][Oo][Pp]\s*\d{1,3}"
    # CUST-0001, not YoY-15%
    r"|(?<![A-Za-z0-9])[A-Za-z]{2,}-\d+(?![\d%％‰百千万亿]|\.\d)"
    # 三件事, 两种来源
    rf"|(?<![\d{_CN}百千万])[\d{_CN}]\s*(?:类|种|件|项|个)"
    r"(?:事|来源|问题|方面|方式|步骤|功能|内容|方向)"
)
# 一千二百万: read_quantities needs a unit after a Chinese numeral.
_CN_AMOUNT = re.compile(rf"[{_CN}][百千万亿]")

# Trusted execution feedback for the second planning pass.
FIGURE_FEEDBACK = {
    "direct_reply_figure": {
        "rule": (
            "上一次选了 direct_response，但 response_message 里写了数字，而这次没有查过"
            "任何数据或资料。回答需要经营数据或公司资料时选 analyze；缺少必要条件时选 "
            "needs_clarification；只是问候、说明能力或用法时仍选 direct_response，"
            "但 response_message 不写任何数字。"
        )
    }
}
NOT_LOOKED_UP = (
    "这个问题要查经营数据或公司资料才能回答，这次没有查成。请换个说法再问一次。"
)
# Shown instead of a reply that states a figure while turning the user away.
PLAIN_REPLIES = {
    "scope_exit": "这个问题不在企业经营分析的范围内。",
    "refuse": "这个请求无法处理。",
}


def states_a_figure(reply: str | None) -> bool:
    for sentence in split_sentences(reply or ""):
        text = _NOT_A_FIGURE.sub(" ", LIST_MARK.sub("", sentence))
        if (
            any(char.isdecimal() for char in text)
            or _CN_AMOUNT.search(text)
            or read_quantities(text)
        ):
            return True
    return False
