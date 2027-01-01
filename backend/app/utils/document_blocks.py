"""One shape for every parsed document: a list of blocks, in reading order."""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from app.utils.document_chunk import (
    LIST_ITEM,
    _is_table_separator,
    _split_overlong_parts,
    _table_cells,
    _table_lines,
    split_paragraphs,
)

BlockKind = Literal["heading", "paragraph", "list", "table", "quote", "code"]


@dataclass(frozen=True)
class Block:
    """One piece of a document that keeps its meaning when read alone.

    ``text`` is Markdown as written, except that a heading leaves out its marks
    and a table is normalized.  ``paragraph`` is the one-based paragraph of
    ``documents.content`` the block starts in; only code may run past it.
    """

    kind: BlockKind
    text: str
    paragraph: int
    level: int = 0
    page: int | None = None
    # Tables only: the first row holds the column names; row_pages has one page per row.
    rows: tuple[tuple[str, ...], ...] = ()
    row_pages: tuple[int, ...] = ()
    ocr: bool = False


# "##小节" without a space is common in Chinese documents; "#1 机组" is not a heading.
_HEADING = re.compile(r"(#{2,6}(?!#)|#(?=\s))\s*(\S.*)")
_FENCE = re.compile(r"(`{3,}|~{3,})[^`]*")
_THEMATIC_BREAK = re.compile(r"([-*_])(?:\s*\1){2,}")
MAX_NUMBERED_HEADING_CHARS = 40
_CN_NUMBER = "[零〇一二三四五六七八九十百]+"
# Outermost first; the levels a document really uses are numbered from 2, because
# level 1 is the title of the whole document.
_NUMBERED_HEADINGS = (
    re.compile(rf"第(?:{_CN_NUMBER}|\d+)章"),
    re.compile(rf"第(?:{_CN_NUMBER}|\d+)节"),
    re.compile(rf"{_CN_NUMBER}、"),
    re.compile(rf"[（(]{_CN_NUMBER}[)）]"),
    re.compile(r"\d{1,2}\.\d{1,2}\s*[^\d\s.%]"),
    re.compile(r"\d{1,2}(?:\.\d{1,2}){2,}\s*[^\d\s.%]"),
)


def _heading_text(text: str) -> str:
    """Without the closing marks of "## 小节 ##"; the mark in "C#" is no such mark."""
    title = text.rstrip("#")
    return title.rstrip() if title[-1:].isspace() else text


def _prose_kind(line: str) -> BlockKind:
    if line.lstrip().startswith(">"):
        return "quote"
    return "list" if LIST_ITEM.match(line) else "paragraph"


def _prose_blocks(lines: Sequence[str], number: int) -> Iterator[Block]:
    """Headings, and runs of lines of one kind."""
    kind: BlockKind = "paragraph"
    run: list[str] = []
    for line in [*lines, None]:
        heading = _HEADING.fullmatch(line.strip()) if line is not None else None
        line_kind = _prose_kind(line) if line is not None else kind
        # An indented line under a list item belongs to that item.
        if run and kind == "list" and line and line[0].isspace():
            line_kind = "list"
        if run and (line is None or heading or line_kind != kind):
            yield Block(kind, "\n".join(run), number)
            run = []
        if heading:
            title = _heading_text(heading[2])
            yield Block("heading", title, number, level=len(heading[1]))
        elif line is not None:
            kind = line_kind
            run.append(line)


def _dash_rows(lines: Sequence[str]) -> set[int]:
    """Rows such as "| - | - |" inside a table: missing values, not a separator."""
    found: set[int] = set()
    in_table = False
    for index, line in enumerate(lines):
        if not line.startswith("|"):
            in_table = False
        elif not _is_table_separator(line):
            continue
        elif not in_table:
            in_table = index > 0 and lines[index - 1].startswith("|")
        elif all(cell in ("", "-", "--") for cell in _table_cells(line)):
            found.add(index)
    return found


def _text_blocks(lines: Sequence[str], number: int) -> Iterator[Block]:
    """The blocks of consecutive lines of one paragraph that hold no code."""
    dashes = _dash_rows(lines)
    # Read as zeros while tables are told apart, so that they count as data.
    masked = [
        line.replace("-", "0") if index in dashes else line
        for index, line in enumerate(lines)
    ]
    end = 0
    for part in _split_overlong_parts(masked):
        start, end = end, end + len(part)
        if len(part) > 1 and part[0][0] == "|" and _is_table_separator(part[1]):
            rows = tuple(
                tuple(_table_cells(lines[index]))
                for index in range(start, end)
                if index in dashes or not _is_table_separator(lines[index])
            )
            if rows:
                yield Block("table", "\n".join(_table_lines(rows)), number, rows=rows)
        else:
            yield from _prose_blocks(part, number)


def _closing_fence(
    lines: Sequence[tuple[int, str]], start: int, marker: str
) -> int | None:
    for index in range(start, len(lines)):
        line = lines[index][1].strip()
        if line.startswith(marker) and not line.strip(marker[0]):
            return index
    return None


def parse_markdown(content: str) -> list[Block]:
    """Blocks of a Markdown document; nothing but rules (---) is left out."""
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = [
        (number, line.rstrip())
        for number, paragraph in enumerate(split_paragraphs(content), start=1)
        for line in paragraph.split("\n")
    ]
    blocks: list[Block] = []
    run: list[str] = []
    run_number = 0
    unclosed: set[str] = set()

    def flush() -> None:
        if run:
            blocks.extend(_text_blocks(run, run_number))
            run.clear()

    index = 0
    while index < len(lines):
        number, line = lines[index]
        text = line.strip()
        fence = _FENCE.fullmatch(text)
        if fence and fence[1] not in unclosed:
            end = _closing_fence(lines, index + 1, fence[1])
            if end is not None:
                flush()
                code = line
                for (above, _), (below, code_line) in zip(
                    lines[index:end], lines[index + 1 : end + 1]
                ):
                    code += ("\n" if above == below else "\n\n") + code_line
                blocks.append(Block("code", code, number))
                index = end + 1
                continue
            # A fence nobody closes must not swallow the rest of the document.
            unclosed.add(fence[1])
        if number != run_number or not text or _THEMATIC_BREAK.fullmatch(text):
            flush()
            run_number = number
        if text and not _THEMATIC_BREAK.fullmatch(text):
            run.append(text if text.startswith("|") else line)
        index += 1
    flush()
    return blocks


def _numbered_rank(line: str) -> int | None:
    line = line.strip()
    if len(line) > MAX_NUMBERED_HEADING_CHARS or line.endswith(tuple("。；，;,")):
        return None
    return next(
        (
            rank
            for rank, pattern in enumerate(_NUMBERED_HEADINGS)
            if pattern.match(line)
        ),
        None,
    )


def parse_plain_text(content: str) -> list[Block]:
    """Like Markdown; a text without any # heading may number its headings instead."""
    blocks = parse_markdown(content)
    if any(block.kind == "heading" for block in blocks):
        return blocks
    ranks = {
        rank
        for block in blocks
        if block.kind == "paragraph"
        for line in block.text.split("\n")
        if (rank := _numbered_rank(line)) is not None
    }
    levels = {rank: min(level, 6) for level, rank in enumerate(sorted(ranks), start=2)}
    result: list[Block] = []
    for block in blocks:
        if block.kind != "paragraph":
            result.append(block)
            continue
        run: list[str] = []
        for line in [*block.text.split("\n"), None]:
            rank = _numbered_rank(line) if line is not None else None
            if run and (line is None or rank is not None):
                result.append(replace(block, text="\n".join(run)))
                run = []
            if line is not None and rank is not None:
                result.append(
                    replace(
                        block, kind="heading", text=line.strip(), level=levels[rank]
                    )
                )
            elif line is not None:
                run.append(line)
    return result


def render_blocks(blocks: Sequence[Block]) -> str:
    """The Markdown stored as documents.content: one paragraph for each block."""
    return "\n\n".join(
        f"{'#' * block.level} {block.text}" if block.kind == "heading" else block.text
        for block in blocks
    )
