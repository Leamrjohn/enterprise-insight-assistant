"""Keep numeric exclusion and citation authorization on the same syntax."""

import re

_OPEN = r"[\[【(（［〔]"
_CLOSE = r"[\]】)）］〕]"
_ID_LIST = r"#?\d+(?:\s*[,，、]\s*#?\d+)*"
_ZERO_WIDTH = re.compile("[\u200b-\u200d\u2060\ufeff]")

CITATION_PATTERN = re.compile(
    # [来源：12]  【来源：12, 13】  (chunk_id=7)  [source: 5]  （引用：#3）
    rf"{_OPEN}\s*(?:来源|引用|source|chunk_id)[\s：:=#]*({_ID_LIST})\s*{_CLOSE}"
    # bare chunk_id 8 / chunk_id: 8 / chunk_id=8
    r"|(?<![A-Za-z0-9_])chunk_id(?:\s*[:：=]\s*|\s+)([0-9]+)(?![A-Za-z0-9_.%])",
    re.IGNORECASE,
)


def citation_ids(text: str) -> list[int]:
    """Every cited chunk id, in order of first appearance."""
    ids: list[int] = []
    for match in CITATION_PATTERN.finditer(_ZERO_WIDTH.sub("", text)):
        ids.extend(
            int(raw) for raw in re.findall(r"\d+", match.group(1) or match.group(2))
        )
    return list(dict.fromkeys(ids))


# Answers without document evidence should carry no source marker at all, so this
# wider net (more brackets and words, up to 10 characters between word and number) only
# rejects. 参考 is left out: data answers legitimately say （参考：去年同期 100）.
_WIDE_OPEN = r"[\[【(（［〔{<「《〈｛〖]"
_WIDE_CLOSE = r"[\]】)）］〕}>」》〉｝〗]"
# ASCII words stand alone, so docker / reference / prefer are not markers, and a
# document code (DOC-SE-0015, operations/DOC-IV-0003) is a title, not a chunk id.
_WIDE_WORDS = (
    r"(?:来源|來源|引用|出处|出處|文档|文檔|资料|資料"
    r"|(?<![a-z])(?:ref|docs?|chunks?|sources?)(?![a-z])(?!-[a-z]))"
)
_LOOSE_CITATION = re.compile(
    rf"{_WIDE_OPEN}[^\]】)）］〕}}>」》〉｝〗]{{0,30}}?{_WIDE_WORDS}"
    rf"[^\]】)）］〕}}>」》〉｝〗]{{0,10}}?\d"
    rf"|{_WIDE_OPEN}\s*{_WIDE_WORDS}\s*{_WIDE_CLOSE}\s*{_WIDE_OPEN}\s*#?\d",
    re.IGNORECASE,
)


# 提前-3 (user approved #2029): 《2025年资料管理办法》 is a document title; one
# with a marker word anywhere inside (《来源：12》, 《管理办法（来源：12）》) is
# still a citation in disguise.  English words keep letter boundaries, so
# 《Resource Guide》 is a title.
_BOOK_TITLE = re.compile(
    r"《(?![^《》\n]*?(?:来源|來源|引用|出处|出處"
    r"|(?<![a-z])(?:sources?|chunks?|ref)(?![a-z])))[^《》\n]{1,60}》",
    re.IGNORECASE,
)


def _without_titles(text: str) -> str:
    return _BOOK_TITLE.sub("《》", _ZERO_WIDTH.sub("", text))


def has_loose_citation(text: str) -> bool:
    return _LOOSE_CITATION.search(_without_titles(text)) is not None


def document_title(name: str | None) -> str | None:
    """《name》 when an uploader's file name is safe to print in an answer, else None."""
    title = f"《{name}》"
    if (
        not name
        or not name.isprintable()
        or not _BOOK_TITLE.fullmatch(title)
        or citation_ids(title)
        or has_unparsed_citation(title)
    ):
        return None
    return title


# What is left after parsed citations are removed but still looks like one
# (第100段, 100-102, a typo'd bracket, {来源：100}, [来源](100)): refused rather than
# silently ignored. Brackets are wide, words stay narrow so 资料来源 prose passes.
_UNPARSED_CITATION = re.compile(
    rf"{_WIDE_OPEN}[^\]】)）］〕}}>」》〉｝〗]{{0,20}}?(?:来源|引用|source|chunk)(?:_id)?"
    r"[\s：:=#第]*\d"
    rf"|{_WIDE_OPEN}\s*(?:来源|引用|source|chunk(?:_id)?)\s*{_WIDE_CLOSE}\s*{_WIDE_OPEN}\s*#?\d",
    re.IGNORECASE,
)


def has_unparsed_citation(text: str) -> bool:
    remainder = CITATION_PATTERN.sub("", _without_titles(text))
    # The loose net too: words between marker and number ({来源：文档100}, [doc100]).
    return bool(
        _UNPARSED_CITATION.search(remainder) or _LOOSE_CITATION.search(remainder)
    )


def has_citation(text: str) -> bool:
    """Any reference written into prose, whether or not a parser can read it."""
    return bool(
        citation_ids(text) or has_loose_citation(text) or has_unparsed_citation(text)
    )
