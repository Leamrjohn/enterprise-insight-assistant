"""A PDF's text layer as document blocks: headings, paragraphs, lists and tables."""

import json
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from statistics import median
from typing import Any

from app.core.text import strip_invisible_chars
from app.utils.document_blocks import (
    Block,
    BlockKind,
    _numbered_rank,
    parse_plain_text,
)
from app.utils.document_chunk import _DIGITS, _YEAR, LIST_ITEM, _table_lines
from app.utils.pdf_ocr import (
    LOW_CONFIDENCE,
    NO_TEXT,
    PAGE_BUDGET,
    OcrPages,
    PdfOcr,
    character_count,
)
from app.utils.pdf_text import (
    MIN_PAGE_LETTERS,
    PDF_EXTRACT_TIMEOUT_SECONDS,
    PdfTextError,
    extract_pdf_pages,
    letter_count,
    run_pdf_child,
)

_LAYOUT_SCRIPT = Path(__file__).with_name("pdf_layout.py")
_MARGIN_SHARE = 0.08
_MIN_REPEATED_PAGES = 3
_HEADING_SIZE_RATIO = 1.15
_MAX_HEADING_CHARS = 80
_HEADING_LEVELS = 3
# Even on a page of short lines only, the right margin is not further left.
_MIN_TEXT_WIDTH_SHARE = 0.8
_COLUMN_TOLERANCE = 3
_DOT_LEADER = re.compile(r"[.．·…]{4,}")
_SENTENCE_END = tuple("。！？；：.!?;:")
# What a line break never separates: a word, or a character and its punctuation.
_FIRST_WORD = re.compile(
    r"[（“‘《【〔(\[]*(?:[!-~]+|.)[，。、；：？！）”’》】〕,.;:?!)\]]*"
)


@dataclass(frozen=True)
class _Line:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    size: float
    # A row of an unruled table, or text side by side: never joined to a neighbour.
    columns: bool = False
    # The edges of the text column it is in, on a page set in two.
    left: float = 0
    right: float | None = None


@dataclass(frozen=True)
class _Table:
    top: float
    lefts: list[float]
    rows: list[tuple[str, ...]]


@dataclass(frozen=True)
class _Page:
    width: float
    height: float
    lines: list[_Line]
    tables: list[_Table] = field(default_factory=list)
    # The page as pypdf reads it, used instead when its columns cannot be told apart;
    # or as recognized, when it is a picture.
    plain: str = ""
    ocr: bool = False
    is_picture: bool = False


@dataclass(frozen=True)
class _Text:
    """Lines joined back into the paragraph, list item or heading they were."""

    text: str
    page: int
    size: float
    columns: bool


def _join(first: str, second: str) -> str:
    """Undo a line break: only words of a spaced script get a space back."""
    if not first or not second:
        return first + second
    spaced = first[-1] < "\u2e80" and second[0] < "\u2e80"
    # An identifier or a date broken after its hyphen, not a dash between words.
    if first[-1] == "-" and first[-2:-1].isalnum():
        spaced = False
    return f"{first} {second}" if spaced else first + second


def _clean(text: str) -> str:
    return " ".join(strip_invisible_chars(text).split())


def _cell(text: str) -> str:
    joined = ""
    for line in text.split("\n"):
        joined = _join(joined, _clean(line))
    return joined.replace("|", "\\|")


def _read_page(page: dict[str, Any]) -> _Page:
    lines = [_Line(**{**line, "text": _clean(line["text"])}) for line in page["lines"]]
    return _Page(
        page["width"],
        page["height"],
        [line for line in lines if line.text],
        [
            _Table(
                table["top"],
                table["lefts"],
                [tuple(_cell(cell) for cell in row) for row in table["rows"]],
            )
            for table in page["tables"]
        ],
        is_picture=page["is_picture"],
    )


def _without_running_lines(pages: Sequence[_Page]) -> list[_Page]:
    """Drop headers and footers: margin lines that repeat, page numbers aside.

    A line that looks the same, size included, anywhere between the margins is
    text: rows of a long list reach into narrow margins and differ only in numbers.
    """

    def look(line: _Line) -> tuple[str, float]:
        return re.sub(r"\d+", "#", line.text), line.size

    def in_margin(page: _Page, line: _Line) -> bool:
        margin = page.height * _MARGIN_SHARE
        return line.bottom <= margin or line.top >= page.height - margin

    counts = Counter(
        found
        for page in pages
        for found in {look(line) for line in page.lines if in_margin(page, line)}
    )
    body = {
        look(line) for page in pages for line in page.lines if not in_margin(page, line)
    }
    needed = max(_MIN_REPEATED_PAGES, len(pages) // 2 + 1)
    running = {found for found, count in counts.items() if count >= needed} - body
    return [
        replace(
            page,
            lines=[
                line
                for line in page.lines
                if not (in_margin(page, line) and look(line) in running)
            ],
        )
        for page in pages
    ]


def _reaches_margin(line: _Line, following: _Line, right: float) -> bool:
    """Whether the next line's first word would not have fitted on this line."""
    word = _FIRST_WORD.match(following.text)
    width = sum(1.0 if char >= "\u2e80" else 0.55 for char in (word[0] if word else ""))
    return line.x1 + width * line.size > right - 1


def _starts_item(line: _Line, previous: _Line) -> bool:
    if LIST_ITEM.match(line.text):
        return True
    if _numbered_rank(line.text) is None:
        return False
    # "加班按" + "1.5 倍计算": a decimal in mid-sentence numbers nothing.
    return not line.text[0].isdigit() or previous.text.endswith(_SENTENCE_END)


def _may_continue(run: Sequence[_Line], line: _Line, right: float) -> bool:
    previous = run[-1]
    indent = line.x0 - line.left
    return not (
        previous.columns
        or line.columns
        # Between a column and the full width of the page.
        or (previous.right is None) != (line.right is None)
        or abs(line.size - previous.size) > previous.size * 0.1
        or not _reaches_margin(previous, line, previous.right or right)
        or _starts_item(line, previous)
        # A first-line indent opens a paragraph; list items indent what follows.
        or (
            indent > previous.x0 - previous.left + 1.5 * line.size
            and indent > run[0].x0 - run[0].left + 0.5 * line.size
            and not LIST_ITEM.match(run[0].text)
        )
    )


def _spacing(previous: _Line, line: _Line) -> float:
    return (line.top - previous.bottom) / max(line.size, 1)


def _right_margins(pages: Sequence[_Page]) -> dict[float, float]:
    """The right edge of the text on pages of each width."""
    margins: dict[float, float] = {}
    for page in pages:
        edge = max((line.x1 for line in page.lines), default=0)
        margins[page.width] = max(
            margins.get(page.width, page.width * _MIN_TEXT_WIDTH_SHARE), edge
        )
    return margins


def _items(pages: Sequence[_Page]) -> Iterator[tuple[int, list[_Text | _Table]]]:
    """Per page, its texts and tables from top to bottom.

    Lines of two pages are never joined, so that every text has one exact page.
    """
    margins = _right_margins(pages)
    spacings = [
        _spacing(previous, line)
        for page in pages
        for previous, line in zip(page.lines, page.lines[1:])
        if _may_continue([previous], line, margins[page.width])
    ]
    # Wider than the usual distance between lines is the start of a paragraph.
    limit = median(spacings) + 0.35 if spacings else 0.0
    for number, page in enumerate(pages, start=1):
        items: list[_Text | _Table] = []
        run: list[_Line] = []

        def flush(items: list = items, run: list = run, number: int = number) -> None:
            if not run:
                return
            text = ""
            for line in run:
                text = _join(text, line.text)
            items.append(_Text(text, number, run[0].size, run[0].columns))
            run.clear()

        # Lines keep the order the page gives them; a table goes in by its top.
        tables = sorted(page.tables, key=lambda table: table.top)
        for line in page.lines:
            while tables and tables[0].top <= line.top:
                flush()
                items.append(tables.pop(0))
            if run and not (
                _may_continue(run, line, margins[page.width])
                and _spacing(run[-1], line) <= limit
            ):
                flush()
            run.append(line)
        flush()
        items.extend(tables)
        yield number, items


class _Headings:
    """Tells headings by font size first, then by numbering such as 第一章 or 1.1."""

    def __init__(self, texts: Sequence[_Text]) -> None:
        sizes: Counter[float] = Counter()
        for text in texts:
            sizes[text.size] += len(text.text)
        self._body = max(sizes, key=lambda size: (sizes[size], -size), default=0.0)
        large = [text for text in texts if self._is_large(text)]
        found = sorted({text.size for text in large}, reverse=True)
        # Level 1 is the title of the whole document, so chapters start at 2.
        has_title = (
            bool(large)
            and large[0].size == found[0]
            and sum(text.size == found[0] for text in large) == 1
        )
        top = 1 if has_title else 2
        ranks = sorted(
            {
                rank
                for text in texts
                if not self._is_large(text) and (rank := self._rank(text)) is not None
            }
        )
        self._levels = {
            key: min(level, top + _HEADING_LEVELS - 1)
            for level, key in enumerate(
                [*(("size", size) for size in found), *(("rank", r) for r in ranks)],
                start=top,
            )
        }

    def _is_large(self, text: _Text) -> bool:
        return (
            text.size > self._body * _HEADING_SIZE_RATIO
            and len(text.text) <= _MAX_HEADING_CHARS
            and not text.columns
            and not text.text.endswith(tuple("。；，;,"))
            # A key figure in large print is no heading.
            and any(char.isalpha() for char in text.text)
        )

    @staticmethod
    def _rank(text: _Text) -> int | None:
        if text.columns or _DOT_LEADER.search(text.text):
            return None
        return _numbered_rank(text.text)

    def level(self, text: _Text) -> int:
        if self._is_large(text):
            return self._levels["size", text.size]
        rank = self._rank(text)
        return 0 if rank is None else self._levels["rank", rank]


def _number_shapes(cells: Sequence[str]) -> list[str]:
    """Each cell with its numbers as 0, or "" when it has none or is only a year."""
    return [
        _DIGITS.sub("0", cell)
        if _DIGITS.search(cell) and not _YEAR.fullmatch(cell)
        else ""
        for cell in cells
    ]


def _continued_rows(
    previous: Block, lefts: Sequence[float], table: _Table
) -> list[tuple[str, ...]] | None:
    """The rows that continue the table of the page before; None if it is another.

    When in doubt it is another table: one table read as two loses less than
    column names read as data.
    """
    if len(lefts) != len(table.lefts) or any(
        abs(left - other) > _COLUMN_TOLERANCE for left, other in zip(lefts, table.lefts)
    ):
        return None
    if table.rows[0] == previous.rows[0]:
        return table.rows[1:]
    shapes = _number_shapes(table.rows[0])
    if any(
        shape and shape == above
        for row in previous.rows[1:][-5:]
        for shape, above in zip(shapes, _number_shapes(row))
    ):
        return table.rows
    return None


def _text_kind(text: str) -> BlockKind:
    return "list" if LIST_ITEM.match(text) else "paragraph"


def _plain_blocks(
    plain: str, known: dict[str, int], ranks: dict[int, int]
) -> Iterator[Block]:
    """A page of plain text, with headings on the levels of the other pages.

    ``known`` has the level of each heading the layout shows on this page, by its
    text without spaces; ``ranks`` that of each numbering, e.g. 第一章, seen so far.
    """
    lines = plain.split("\n")
    run: list[str] = []

    def flush() -> Iterator[Block]:
        for block in parse_plain_text("\n".join(run)):
            if block.kind == "heading":
                rank = _numbered_rank(block.text)
                if _DOT_LEADER.search(block.text):
                    block = replace(block, kind="paragraph", level=0)
                elif rank is not None:
                    outer = [level for r, level in ranks.items() if r < rank]
                    level = max(outer, default=block.level - 1) + 1
                    block = replace(block, level=ranks.setdefault(rank, min(level, 6)))
            yield block
        run.clear()

    index = 0
    while index < len(lines):
        # A long heading takes several lines.
        for count in (3, 2, 1):
            title = " ".join(lines[index : index + count])
            level = known.get("".join(title.split()))
            if level:
                yield from flush()
                yield Block("heading", _clean(title), 0, level=level)
                break
        else:
            run.append(lines[index])
        index += count
    yield from flush()


def layout_blocks(pages: Sequence[_Page]) -> list[Block]:
    """Blocks in reading order, each a paragraph of its own in documents.content."""
    paged = list(_items(_without_running_lines(pages)))
    headings = _Headings(
        [item for _, items in paged for item in items if isinstance(item, _Text)]
    )
    ranks: dict[int, int] = {}
    for _, items in paged:
        for item in items:
            if isinstance(item, _Text) and (level := headings.level(item)):
                rank = _numbered_rank(item.text)
                if rank is not None:
                    ranks.setdefault(rank, level)
    blocks: list[Block] = []
    # The columns of the last table, while it is the last thing on its page.
    open_lefts: list[float] | None = None
    open_page = 0

    def add(kind: BlockKind, text: str, page: int, **fields: Any) -> None:
        blocks.append(Block(kind, text, len(blocks) + 1, page=page, **fields))

    for page, items in paged:
        if plain := pages[page - 1].plain:
            known = {
                "".join(item.text.split()): headings.level(item)
                for item in items
                if isinstance(item, _Text)
            }
            for block in _plain_blocks(plain, known, ranks):
                # A blank line in code would shift the paragraphs after it.
                text = re.sub(r"\n{2,}", "\n", block.text)
                row_pages = (page,) * len(block.rows)
                fields = {"level": block.level, "rows": block.rows}
                fields["ocr"] = pages[page - 1].ocr
                add(block.kind, text, page, row_pages=row_pages, **fields)
            open_lefts = None
            continue
        for index, item in enumerate(items):
            if isinstance(item, _Text):
                level = headings.level(item)
                kind = "heading" if level else _text_kind(item.text)
                add(kind, item.text, page, level=level)
                continue
            rows = None
            if index == 0 and open_lefts is not None and open_page == page - 1:
                rows = _continued_rows(blocks[-1], open_lefts, item)
            if rows is not None:
                table = blocks[-1]
                all_rows = (*table.rows, *rows)
                blocks[-1] = replace(
                    table,
                    rows=all_rows,
                    row_pages=(*table.row_pages, *(page for _ in rows)),
                )
            else:
                rows = item.rows
                # One cell across the first row names the table, not its columns.
                if len(rows) > 1 and rows[0][0] and len(set(rows[0])) == 1:
                    add("paragraph", rows[0][0], page)
                    rows = rows[1:]
                add("table", "", page, rows=tuple(rows), row_pages=(page,) * len(rows))
            open_lefts, open_page = item.lefts, page
        if not items or isinstance(items[-1], _Text):
            open_lefts = None
    return [
        replace(block, text="\n".join(_table_lines(block.rows)))
        if block.kind == "table"
        else block
        for block in blocks
    ]


def _empty_pages(blocks: Sequence[Block], count: int) -> list[int]:
    with_text = {page for block in blocks for page in (block.page, *block.row_pages)}
    return [number for number in range(1, count + 1) if number not in with_text]


def _scanned_pages(pages: Sequence[_Page], empty: Sequence[int]) -> dict[int, int]:
    """The pages to recognize, each with the characters it already has as text.

    A page is a scan too when only a stamp or a scanner's mark is text on it.
    """

    def text(page: _Page) -> str:
        cells = [cell for table in page.tables for row in table.rows for cell in row]
        return " ".join([*(line.text for line in page.lines), *cells])

    own_text = map(text, _without_running_lines(pages))
    return {
        number: character_count(text(page))
        for number, (page, own) in enumerate(zip(pages, own_text), start=1)
        if number in empty or (page.is_picture and letter_count(own) < MIN_PAGE_LETTERS)
    }


def parse_pdf(
    file_path: Path,
    *,
    timeout_seconds: float = PDF_EXTRACT_TIMEOUT_SECONDS,
    ocr: PdfOcr | None = None,
) -> tuple[list[Block], dict[str, Any]]:
    """The PDF's blocks and its parse report; PdfTextError when it cannot be read.

    ``ocr`` reads the pages that are pictures.  Those it cannot read are reported as
    empty and keep what is text on them: a stamp, or all of a short notice that has
    a background picture.
    """
    output = run_pdf_child(_LAYOUT_SCRIPT, file_path, timeout_seconds=timeout_seconds)
    layout = json.loads(output)
    pages = [_read_page(page) for page in layout["pages"]]
    unclear = [
        number
        for number, page in enumerate(layout["pages"], start=1)
        if page["columns_unclear"]
    ]
    if unclear:
        plain = extract_pdf_pages(file_path, timeout_seconds=timeout_seconds)
        if len(plain) != len(pages):
            raise PdfTextError("pdf_structure_invalid")
        for number in unclear:
            # "" keeps the lines as they are: out of order is better than lost.
            text = strip_invisible_chars(plain[number - 1]).strip()
            pages[number - 1] = replace(pages[number - 1], plain=text)
    blocks = layout_blocks(pages)
    recognized = OcrPages()
    empty = _empty_pages(blocks, len(pages))
    if ocr and (scanned := _scanned_pages(pages, empty)):
        recognized = ocr.read(file_path, scanned)
        for number, text in recognized.texts.items():
            pages[number - 1] = replace(pages[number - 1], plain=text, ocr=True)
        blocks = layout_blocks(pages)
        empty = sorted(page for unread in recognized.unread.values() for page in unread)
    if not blocks:
        if not recognized.unread:
            raise PdfTextError("pdf_no_text")
        was_read = recognized.unread.keys() <= {NO_TEXT, LOW_CONFIDENCE, PAGE_BUDGET}
        raise PdfTextError(NO_TEXT if was_read else "pdf_ocr_incomplete")
    unread = {"pdf_columns_unclear": unclear} if unclear else {}
    unread |= recognized.unread
    return blocks, {
        "parser": "pdfplumber",
        "parser_version": layout["version"],
        "pages": len(pages),
        "empty_pages": empty,
        "ocr_pages": sorted(recognized.texts),
        "tables": sum(block.kind == "table" for block in blocks),
        "warnings": [
            f"{reason}:{','.join(map(str, numbers))}"
            for reason, numbers in unread.items()
        ],
    }
