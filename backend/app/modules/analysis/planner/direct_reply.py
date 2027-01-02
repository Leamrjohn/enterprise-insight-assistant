"""W3-4 (decision 52): a direct reply states no business figure or conclusion,
since nothing was looked up for it.

Code decides, without a model: whatever still reads as an amount once dates,
codes and fixed phrases are taken out, and the usual ways to state a trend or a
ranking.  A bare "是的" or "没有" says what the question says, so it needs evidence
too unless the question is about the assistant.  shortcut: "你能确认这是坏账吗" counts
as about the assistant; telling those apart needs a model's judgment.
"""

import re

from app.modules.knowledge.rag.support import split_sentences
from app.modules.reporting.numeric_validation import LIST_MARK
from app.modules.reporting.placeholders import read_quantities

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
    # 对比两个区域, not 有3个区域下滑
    rf"|(?:对比|比较)\s*[\d{_CN}]\s*个(?:区域|客户|产品|指标|部门|季度|月|时间段)"
)
# 一千二百万: read_quantities needs a unit after a Chinese numeral.
_CN_AMOUNT = re.compile(rf"[{_CN}][百千万亿]")
_TREND = "(?:下降|上升|增长|下滑|减少|增加|上涨|回升|恶化|改善|走低|走高)"
_CONCLUSION = re.compile(
    # 华东在下降, 下降了; not 下降的原因
    rf"(?:在|持续|继续|不断|明显|有所|出现|呈现?|大幅|小幅|略有|整体|逐[年月季])\s*了?{_TREND}"
    rf"|{_TREND}了"
    # 前3名是甲, 前三大客户分别为甲
    rf"|(?<![目此之以先提当])前\s*[\d{_CN}]{{1,3}}\s*[名位大的].{{0,12}}?(?:是|为|有|包括|依次|[：:])"
    # 销售额最高的是华东, 华东更高
    r"|最[高低大小多少好差快慢]的.{0,8}?(?:是|为)|更[高低大小多少好差快慢]$"
)
_CLAUSE_END = re.compile(r"[，,。！!？?；;\n“”\"「」]")
# A clause that asks, or says what could be asked, states nothing.
_ASKS_OR_OFFERS = re.compile(
    r"什么|哪|谁|多少|怎么|如何|为何|是否|有没有|吗|帮|可以(?!看[到出]|发现|说)"
)
# A whole clause that only says yes or no: 是的, 没有, 没有下降.
_YES_OR_NO = re.compile(
    r"(?:是的?|对的?|没错|(?:确实|的确)(?:如此|是)?|是这样的?|应该是的?|不是的?|不对|有的?|会的"
    rf"|(?:并?没有?|并?未|有)(?:明显|出现)?{_TREND}?)[呀啊呢哦]?"
)
_QUESTION_CLAUSE = re.compile(r"[^，,。！!；;\n？?]+[？?]?")
# Any question mark: 没有 to 有哪些客户逾期？ is a conclusion too.
_ASKS_YES_OR_NO = re.compile(r"吗|是否|是不是|有没有|对不对|[对是]吧|没有?$|[？?]$")
# What the assistant is or can do, how to ask, what a word means; not 你能看出华东下降了吗.
_ABOUT_US = re.compile(
    rf"^(?!.*(?:(?:在|持续|是否|有没有){_TREND}|(?:{_TREND}|[涨跌降])了)(?:吗|没有?)?[？?]?$).*?"
    r"(?:(?:[你您]们?|系统|助手|机器人|这里)(?:都|也|还)?(?:能|会|可以|支持|是(?!说)|有|叫|在|记)"
    r"|^\s*(?:请问)?(?:还|也)?(?:能不能|能否|可不可以|能|可以|支持)"
    r"(?:帮|查|看(?![出到])|问|分析|对比|比较|统计)"
    r"|说清|提问|是指|指的是)"
)

# Trusted execution feedback for the second planning pass.
FIGURE_FEEDBACK = {
    "direct_reply_figure": {
        "rule": (
            "上一次选了 direct_response，但 response_message 里写了数字或经营结论"
            "（对业务问题只答“是的”“没有”也算），"
            "而这次没有查过任何数据或资料。回答需要经营数据或公司资料时选 analyze；缺少必要条件时选 "
            "needs_clarification；只是问候、说明能力或用法时仍选 direct_response，"
            "但 response_message 不写任何数字和经营结论。"
        )
    }
}
NOT_LOOKED_UP = (
    "这个问题要查经营数据或公司资料才能回答，这次没有查成。请换个说法再问一次。"
)
# Shown instead of a reply that states a finding while turning the user away.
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


def answers_yes_or_no(reply: str | None, question: str) -> bool:
    """#305: a bare yes or no to a question that is not about the assistant."""
    return any(
        _YES_OR_NO.fullmatch(clause.strip())
        for clause in _CLAUSE_END.split(reply or "")
    ) and any(
        _ASKS_YES_OR_NO.search(clause) and not _ABOUT_US.search(clause)
        for clause in _QUESTION_CLAUSE.findall(question)
    )


def states_a_finding(reply: str | None, question: str = "") -> bool:
    """A figure, trend or ranking, or a yes or no to a business ``question``."""
    if answers_yes_or_no(reply, question):
        return True
    return states_a_figure(reply) or any(
        _CONCLUSION.search(clause.strip()) and not _ASKS_OR_OFFERS.search(clause)
        for clause in _CLAUSE_END.split(reply or "")
    )
