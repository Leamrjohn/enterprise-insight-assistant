import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import count as counter
from math import inf
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.exceptions import DocumentTooLargeError
from app.utils.docx_blocks import DOCX_EXTENSION, extract_docx_text
from app.utils.html_blocks import HTML_EXTENSIONS, extract_html_text
from app.utils.pdf_text import extract_pdf_pages, is_pdf_file_header

if TYPE_CHECKING:
    from app.utils.document_blocks import Block

PARAGRAPH_CHUNK_STRATEGY = "paragraph_v1"
SLIDING_WINDOW_CHUNK_STRATEGY = "sliding_window_v1"
PASSAGE_CHUNK_STRATEGY = "passage_v1"
# The children and the parents of chunk_blocks.
PASSAGE_V2_CHUNK_STRATEGY = "passage_v2"
SECTION_CHUNK_STRATEGY = "section_v1"
# What a search may name.  Parents are read through their children, never searched.
SUPPORTED_CHUNK_STRATEGIES = frozenset(
    {
        PARAGRAPH_CHUNK_STRATEGY,
        SLIDING_WINDOW_CHUNK_STRATEGY,
        PASSAGE_CHUNK_STRATEGY,
        PASSAGE_V2_CHUNK_STRATEGY,
    }
)


@dataclass(frozen=True)
class TableRows:
    """Which data rows of which table a chunk holds; all are one-based."""

    table: int
    row_start: int
    row_end: int
    caption: str = ""


@dataclass(frozen=True)
class ChunkText:
    """Extracted text plus the original paragraph range (one-based)."""

    content: str
    paragraph_start: int
    paragraph_end: int
    page_number: int | None = None
    # Only chunk_blocks fills these.
    page_end: int | None = None
    heading_path: tuple[str, ...] = ()
    block_types: tuple[str, ...] = ()
    tables: tuple[TableRows, ...] = ()
    ocr: bool = False
    # The position of its parent in the parents returned with it.
    parent_index: int | None = None


def split_paragraphs(content: str) -> list[str]:
    return [p.strip() for p in content.split("\n\n") if p.strip()]


_NON_WHITESPACE_RE = re.compile(r"\S+")


def paragraph_groups(content: str, max_tokens: int = 512) -> list[ChunkText]:
    """Group paragraphs up to max_tokens words, keeping overlong paragraphs intact."""
    paragraphs = split_paragraphs(content)
    groups: list[ChunkText] = []
    buffer: list[str] = []
    buffer_start = 0
    token_count = 0

    for paragraph_index, paragraph in enumerate(paragraphs, start=1):
        word_count = len(paragraph.split())

        if word_count > max_tokens:
            if buffer:
                groups.append(
                    ChunkText(
                        "\n\n".join(buffer),
                        buffer_start,
                        paragraph_index - 1,
                    )
                )
                buffer = []
                token_count = 0
            groups.append(ChunkText(paragraph, paragraph_index, paragraph_index))
            continue

        if token_count + word_count > max_tokens and buffer:
            groups.append(
                ChunkText(
                    "\n\n".join(buffer),
                    buffer_start,
                    paragraph_index - 1,
                )
            )
            buffer = []
            token_count = 0

        if not buffer:
            buffer_start = paragraph_index
        buffer.append(paragraph)
        token_count += word_count

    if buffer:
        groups.append(ChunkText("\n\n".join(buffer), buffer_start, len(paragraphs)))

    return groups


def _split_long_line_by_whitespace(line: str, max_tokens: int) -> list[str]:
    """Cut a single overlong line at whitespace boundaries using original substrings."""
    matches = list(_NON_WHITESPACE_RE.finditer(line))
    return [
        line[
            matches[start].start() : matches[
                min(start + max_tokens, len(matches)) - 1
            ].end()
        ]
        for start in range(0, len(matches), max_tokens)
    ]


def _split_overlong_text(text: str, max_tokens: int) -> list[str]:
    """Pack whole lines up to max_tokens words; split only lines that exceed it alone."""
    pieces: list[str] = []
    line_buffer: list[str] = []
    word_total = 0

    def flush() -> None:
        nonlocal word_total
        if not line_buffer:
            return
        joined = "\n".join(line_buffer).strip()
        if joined:
            pieces.append(joined)
        line_buffer.clear()
        word_total = 0

    for line in text.split("\n"):
        line_words = len(line.split())
        if line_words > max_tokens:
            flush()
            pieces.extend(_split_long_line_by_whitespace(line, max_tokens))
            continue
        if word_total + line_words > max_tokens and line_buffer:
            flush()
        line_buffer.append(line)
        word_total += line_words

    flush()
    return pieces


def split_paragraph_groups(
    groups: Sequence[ChunkText], max_tokens: int = 512
) -> list[ChunkText]:
    """Expand overlong paragraph groups into <= max_tokens chunks without losing newlines."""
    chunks: list[ChunkText] = []
    for group in groups:
        if len(group.content.split()) <= max_tokens:
            chunks.append(group)
            continue
        for piece in _split_overlong_text(group.content, max_tokens):
            chunks.append(replace(group, content=piece))
    return chunks


def chunk_text_with_metadata(content: str, max_tokens: int = 512) -> list[ChunkText]:
    """Split text while retaining its one-based paragraph range."""
    return split_paragraph_groups(
        paragraph_groups(content, max_tokens=max_tokens), max_tokens=max_tokens
    )


def chunk_text(content: str, max_tokens: int = 512) -> list[str]:
    """将文本分块，每块不超过 max_tokens 个词。"""
    return [
        chunk.content
        for chunk in chunk_text_with_metadata(content, max_tokens=max_tokens)
    ]


def chunk_text_with_sliding_window(
    content: str,
    *,
    max_chars: int = 900,
    overlap_chars: int = 120,
) -> list[ChunkText]:
    """Split text into overlapping character windows while preserving paragraph bounds.

    This intentionally measures characters, not whitespace-delimited words, so a
    Chinese document without spaces still has a bounded representation.  It is a
    distinct, versioned retrieval candidate rather than a replacement for the
    paragraph-oriented baseline.
    """
    if max_chars <= 0 or not 0 <= overlap_chars < max_chars:
        raise ValueError("sliding-window bounds are invalid")
    if not content.strip():
        return []

    paragraph_starts: list[int] = []
    cursor = 0
    for raw_paragraph in content.split("\n\n"):
        start = content.find(raw_paragraph, cursor)
        cursor = start + len(raw_paragraph) + 2
        if raw_paragraph.strip():
            paragraph_starts.append(
                start + len(raw_paragraph) - len(raw_paragraph.lstrip())
            )

    def paragraph_number(position: int) -> int:
        return max(bisect_right(paragraph_starts, position), 1)

    chunks: list[ChunkText] = []
    start = 0
    content_length = len(content)
    while start < content_length:
        end = min(start + max_chars, content_length)
        if end < content_length:
            boundary = max(
                content.rfind(marker, max(start + max_chars - 160, start), end)
                for marker in ("。", "！", "？", ".", "!", "?", "\n")
            )
            if boundary >= start:
                end = boundary + 1
        chunk_content = content[start:end].strip()
        if chunk_content:
            chunks.append(
                ChunkText(
                    content=chunk_content,
                    paragraph_start=paragraph_number(start),
                    paragraph_end=paragraph_number(max(start, end - 1)),
                )
            )
        if end >= content_length:
            break
        start = max(end - overlap_chars, start + 1)
    return chunks


# The local embedding model reads about 128 tokens, roughly 220 Chinese characters.
MAX_PASSAGE_BODY_CHARS = 160
MAX_PASSAGE_TITLE_CHARS = 40
MAX_PASSAGE_HEADING_CHARS = 24
MAX_PASSAGE_IDENTIFIERS = 3
MAX_PASSAGE_COLUMN_CHARS = 24
MAX_PASSAGE_ROW_KEY_CHARS = 40
# The word limit of paragraph_groups: a longer paragraph is a group of its own.
MAX_PARAGRAPH_WORDS = 512
# Passages repeat titles and table headers; see passage_char_limit.
MIN_PASSAGE_CHAR_LIMIT = 10_000_000
MAX_PASSAGE_CHAR_LIMIT = 50_000_000
MAX_PASSAGE_CHAR_RATIO = 8
# Each passage also costs a row and an embedding, however short it is.  A 20 MB file
# gives about 65,000 of them as prose and 340,000 as a list of one-line sections.
MAX_PASSAGES = 400_000
_CELL_BORDER = re.compile(r"(?<!\\)\|")
# The lookbehind changes no match; it keeps a long run of capitals from being rescanned.
_IDENTIFIER = re.compile(r"(?<![A-Z])[A-Z]{2,}-\d[\dA-Z-]*")
_SENTENCE_END = re.compile(r"(?<=[。！？；;])")
_PADDED_MONTH = re.compile(r"(\d{4}年)0(\d月)")


def passage_char_limit(content_length: int) -> int:
    """The most characters all passages of a text this long may hold together."""
    return min(
        max(MIN_PASSAGE_CHAR_LIMIT, MAX_PASSAGE_CHAR_RATIO * content_length),
        MAX_PASSAGE_CHAR_LIMIT,
    )


@dataclass
class _Allowance:
    """What the chunks of one strategy may still hold together."""

    chars: float
    chunks: float

    def take(self, chunk: ChunkText) -> None:
        # Every chunk stores its headings too, however little text it has.
        self.chars -= len(chunk.content) + sum(map(len, chunk.heading_path))
        self.chunks -= 1
        if self.chars < 0 or self.chunks < 0:
            raise DocumentTooLargeError("Document is too large once cut into passages")

    def give_back(self, chunks: Iterable[ChunkText]) -> None:
        for chunk in chunks:
            self.chars += len(chunk.content) + sum(map(len, chunk.heading_path))
            self.chunks += 1


def _title_sections(paragraphs: list[str]) -> list[list[tuple[int, str]]]:
    """Group numbered paragraphs under their top-level title.

    A second title straight after the first, with no body between them, is the
    same document's cover, so it does not start a new section.
    """
    sections: list[list[tuple[int, str]]] = [[]]
    has_body = False
    for number, paragraph in enumerate(paragraphs, start=1):
        if paragraph.startswith("# ") and has_body:
            sections.append([])
            has_body = False
        sections[-1].append((number, paragraph))
        # A heading with text under it in the same paragraph is body too.
        is_cover_line = paragraph.startswith((">", "---")) or (
            paragraph.startswith("#") and "\n" not in paragraph
        )
        has_body = has_body or not is_cover_line
    return sections


def _section_context(
    section: list[tuple[int, str]], default_title: str
) -> tuple[str, str]:
    title = next(
        (text[2:].split("\n", 1)[0].strip() for _, text in section if text[:2] == "# "),
        default_title,
    )
    text = "\n".join(paragraph for _, paragraph in section)
    identifiers = list(dict.fromkeys(_IDENTIFIER.findall(text)))
    return (
        title[:MAX_PASSAGE_TITLE_CHARS],
        " ".join(identifiers[:MAX_PASSAGE_IDENTIFIERS]),
    )


def _split_line(line: str, max_chars: int) -> Iterator[str]:
    """Keep a line whole when it fits; otherwise cut at sentence ends, then by length."""
    if len(line) <= max_chars:
        yield line
        return
    for sentence in _SENTENCE_END.split(line):
        start = 0
        while len(sentence) - start > max_chars:
            yield sentence[start : start + max_chars]
            start += max_chars
        if sentence[start:].strip():
            yield sentence[start:]


def _table_cells(line: str) -> list[str]:
    """The cells of one Markdown table row; an escaped pipe stays inside its cell."""
    cells = _CELL_BORDER.split(line)[1:]
    if cells and not cells[-1].strip():
        cells.pop()
    return [cell.strip() for cell in cells]


def _table_row(cells: Sequence[str]) -> str:
    return f"| {' | '.join(cells)} |"


def _table_lines(rows: Sequence[Sequence[str]]) -> list[str]:
    """Markdown lines of a table whose first row holds the column names."""
    lines = [_table_row(row) for row in rows]
    return [*lines[:1], "|" + "---|" * len(rows[0]), *lines[1:]] if lines else []


def _shorten_column_name(name: str, max_chars: int, suffix: str = "") -> str:
    limit = max_chars - len(suffix)
    if limit <= 1:
        return suffix[-max_chars:]
    if len(name) <= limit:
        return f"{name}{suffix}"
    head = (limit - 1) // 2
    tail = limit - 1 - head
    return f"{name[:head]}…{name[-tail:]}{suffix}"


def _column_names(
    header_line: str, max_chars: int = MAX_PASSAGE_COLUMN_CHARS
) -> list[str]:
    """Shorten long column names while keeping both ends; number any that collide."""
    return _shorten_column_names(_table_cells(header_line), max_chars)


def _shorten_column_names(raw_names: Sequence[str], max_chars: int) -> list[str]:
    short_names = [_shorten_column_name(name, max_chars) for name in raw_names]
    counts = Counter(name for name in short_names if name)
    return [
        _shorten_column_name(raw, max_chars, f"（第{index}列）")
        if short and counts[short] > 1
        else short
        for index, (raw, short) in enumerate(zip(raw_names, short_names), start=1)
    ]


def _labelled_rows(lines: list[str], max_chars: int) -> Iterator[str]:
    """Each table row as "column：value" pairs that make sense without the header.

    A row that needs several units repeats its first pair in each, so a value is
    never separated from its column or from the row it belongs to.
    """
    names = _column_names(lines[0])
    # Without a separator line the second line is data, and the first may be a
    # title rather than column names, so it is also kept as text.
    has_separator = not lines[1].strip("|:- \t")
    rows = lines[2:] if has_separator else lines[1:]
    if not has_separator:
        yield from _split_line(lines[0], max_chars)
    for row in rows:
        if not row.startswith("|"):
            yield from _split_line(row, max_chars)
            continue
        key = unit = ""
        for index, cell in enumerate(_table_cells(row)):
            name = names[index] if index < len(names) else ""
            prefix = f"{name}：" if name else ""
            room = max_chars - MAX_PASSAGE_ROW_KEY_CHARS - len(prefix) - 1
            for piece in _split_line(cell or "（空）", max(room, 1)):
                pair = prefix + piece
                if not key:
                    key = pair
                    if len(key) > MAX_PASSAGE_ROW_KEY_CHARS:
                        key = key[: MAX_PASSAGE_ROW_KEY_CHARS - 1] + "…"
                    unit = pair
                elif len(unit) + 1 + len(pair) <= max_chars:
                    unit = f"{unit}；{pair}"
                else:
                    yield unit
                    unit = f"{key}；{pair}"
        if unit:
            yield unit


def _is_table_separator(line: str) -> bool:
    return line.startswith("|") and "-" in line and not line.strip("|:- \t")


_AMOUNT = re.compile(r"[-+]?[¥$]?\d[\d,]*(?:\.\d+)?%?")
_YEAR = re.compile(r"(?:19|20)\d{2}")
_DIGITS = re.compile(r"\d[\d,.]*")


def _holds_amount(cells: list[str]) -> bool:
    return any(_AMOUNT.fullmatch(cell) and not _YEAR.fullmatch(cell) for cell in cells)


def _named_width(cells: list[str]) -> int:
    """The number of cells up to the last one with text."""
    return max((i for i, cell in enumerate(cells, start=1) if cell), default=0)


def _is_next_header(
    lines: list[str], index: int, header: frozenset[str], width: int, has_amount: bool
) -> bool:
    """Whether a row is the header of another table than the one it follows.

    ``header``, ``width`` and ``has_amount`` describe that table's own header.

    A separator may also just divide rows, e.g. above a total: the row before it
    then holds amounts, or numbers written like those right above it (CUST-0044
    and CUST-0045, 12万元 and 15万元), or itself follows a separator.
    """
    if (
        index + 1 >= len(lines)
        or not _is_table_separator(lines[index + 1])
        or _is_table_separator(lines[index])
    ):
        return False
    cells = _table_cells(lines[index])
    if _holds_amount(cells) or any(
        _DIGITS.search(cell)
        and not _YEAR.fullmatch(cell)
        and _DIGITS.sub("0", cell) == _DIGITS.sub("0", above)
        for cell, above in zip(cells, _table_cells(lines[index - 1]))
    ):
        return False
    if not _is_table_separator(lines[index - 1]):
        return True
    # Between two separators: a new table only if it plainly has other columns.
    # shortcut: a same-width table sharing no column name reads as rows, e.g. a row
    # of units; revisit if real documents put such tables after a separator.
    separator_width = len(_table_cells(lines[index + 1]))
    return (
        _named_width(cells) == separator_width != width
        or has_amount
        or any(cell and cell in header for cell in cells)
    )


def _split_overlong_parts(lines: list[str]) -> list[list[str]]:
    """Split an overlong paragraph into prose runs and header+separator tables."""
    parts: list[list[str]] = []
    prose: list[str] = []
    index = 0
    while index < len(lines):
        if (
            lines[index].startswith("|")
            and index + 1 < len(lines)
            and _is_table_separator(lines[index + 1])
        ):
            if prose:
                parts.append(prose)
                prose = []
            end = index + 2
            header = _table_cells(lines[index])
            # Read once: a long header above many separators is slow to read again.
            names = frozenset(header)
            width, has_amount = _named_width(header), _holds_amount(header)
            while (
                end < len(lines)
                and lines[end].startswith("|")
                and not _is_next_header(lines, end, names, width, has_amount)
            ):
                end += 1
            parts.append(lines[index:end])
            index = end
        else:
            prose.append(lines[index])
            index += 1
    if prose:
        parts.append(prose)
    return parts


def _body_units(
    lines: list[str], max_chars: int, *, overlong: bool = False
) -> tuple[Iterable[str], str]:
    """The units to pack, and the header a table's pieces must each repeat.

    The units are made as they are packed, so a refused text never holds them all.
    """
    if overlong and len(lines) == 2:
        # A header with no rows under it, or two title rows: keep them as text.
        return (piece for line in lines for piece in _split_line(line, max_chars)), ""
    is_table = len(lines) >= 2 and all(line.startswith("|") for line in lines[:2])
    header = "\n".join(lines[:2]) if is_table else ""
    rows = lines[2:] if is_table else lines
    limit = max_chars - len(header) - 1 if header else max_chars
    if header and overlong and any(len(row) > limit for row in rows):
        return _labelled_rows(lines, max_chars), ""
    return (
        piece for line in rows for piece in _split_line(line, max(limit, 1))
    ), header


def _section_passages(
    section: list[tuple[int, str]],
    max_chars: int,
    default_title: str,
    pages: Sequence[int | None],
    chunks: list[ChunkText],
    chars_left: int,
) -> int:
    """Add the passages of one section; returns how many characters are left."""
    title, identifiers = _section_context(section, default_title)
    heading = ""
    table_header = ""
    buffer: list[str] = []
    start = end = 0

    def flush() -> None:
        nonlocal chars_left
        if not buffer:
            return
        # Under the title with no section yet, the heading is the title itself.
        parts = (title, identifiers, "" if heading == title else heading)
        label = "｜".join(part for part in parts if part)
        # People ask about 2025年7月 or 2025年07月, so the label says both.
        label = _PADDED_MONTH.sub(r"\1\2（\g<0>）", label)
        body = "\n".join(([table_header] if table_header else []) + buffer)
        text = f"{label}\n{body}" if label else body
        chars_left -= len(text)
        if chars_left < 0 or len(chunks) >= MAX_PASSAGES:
            raise DocumentTooLargeError("Document is too large once cut into passages")
        chunks.append(ChunkText(text, start, end, pages[start - 1]))
        buffer.clear()

    for number, paragraph in section:
        # A passage never spans two pages, so the page it cites is exact.
        if buffer and pages[number - 1] != pages[end - 1]:
            flush()
        overlong = len(paragraph.split()) > MAX_PARAGRAPH_WORDS
        lines = [line.strip() for line in paragraph.split("\n") if line.strip()]
        if lines[0].startswith("#"):
            flush()
            heading = lines[0].lstrip("# ").strip()[:MAX_PASSAGE_HEADING_CHARS]
            lines = lines[1:]
        if not lines or (
            not overlong and (lines[0] == "---" or lines[0].startswith(">"))
        ):
            continue
        # Only paragraphs over 512 words were flattened before R1; shorter ones
        # keep the exact passages and skip rules their citations already point at.
        parts = _split_overlong_parts(lines) if overlong else [lines]
        for part in parts:
            units, header = _body_units(part, max_chars, overlong=overlong)
            if header != table_header:
                flush()
                table_header = header
            room = max_chars - len(table_header)
            for unit in units:
                if buffer and len("\n".join([*buffer, unit])) > room:
                    flush()
                if not buffer:
                    start = number
                buffer.append(unit)
                end = number
    flush()
    return chars_left


def chunk_text_with_passages(
    content: str,
    *,
    max_chars: int = MAX_PASSAGE_BODY_CHARS,
    document_name: str = "",
    pages: Sequence[int | None] | None = None,
) -> list[ChunkText]:
    """Split text into short passages that each say which document they came from.

    Length is counted in characters, so Chinese text is really bounded, and short
    enough for the embedding model to read all of it.  Cutting a document apart
    loses what its opening said, so every passage repeats the title, the section
    heading and the document's identifiers.  A document with no title of its own
    uses ``document_name``.  ``pages`` is the page number of each paragraph.  Raises
    DocumentTooLargeError past MAX_PASSAGES passages, or past passage_char_limit
    characters in all of them.
    """
    if max_chars <= 0:
        raise ValueError("passage bound is invalid")
    paragraphs = split_paragraphs(content)
    if pages is not None:
        if len(pages) != len(paragraphs):
            raise ValueError("page count must match paragraph count")
        if any(page is not None and page <= 0 for page in pages):
            raise ValueError("page numbers must be positive")
    if any(paragraph.startswith("# ") for paragraph in paragraphs):
        document_name = ""
    resolved_pages = pages if pages is not None else [None] * len(paragraphs)
    chunks: list[ChunkText] = []
    chars_left = passage_char_limit(len(content))
    for section in _title_sections(paragraphs):
        chars_left = _section_passages(
            section, max_chars, document_name, resolved_pages, chunks, chars_left
        )
    return chunks


MIN_BLOCK_CHUNK_TOKENS = 48
# Text with more characters than this for each token allowed is taken as too long
# without running the tokenizer, which is slow on it.
MAX_TOKEN_CHARS = 16
# A line above a table (its name or unit), or above a list ("要求如下："), that
# every piece of that table or list repeats.
MAX_CONTEXT_CHARS = 40
# Every chunk stores the headings above it, so an endless one is cut there.
MAX_PATH_HEADING_CHARS = 200
_SENTENCE_BOUNDARY = re.compile(r"(?<=[。！？；;\n])")
_LINE_BOUNDARY = re.compile(r"(?<=\n)")
LIST_ITEM = re.compile(
    r"\s*(?:[-*+•]\s|\d{1,3}(?:\.\s|[、)）])|[（(]\d{1,3}[)）]|[①-⑳])"
)


def _double_months(text: str) -> str:
    return _PADDED_MONTH.sub(r"\1\2（\g<0>）", text)


def _join(*parts: str) -> str:
    return "\n".join(part for part in parts if part)


def _fitting_length(text: str, start: int, fits: Callable[[str], bool]) -> int:
    """How much of the text from ``start`` fits; never measures far past that."""
    length = len(text) - start
    low, high = 0, 1
    while high < length and fits(text[start : start + high]):
        low, high = high, high * 2
    high = min(high, length)
    if fits(text[start : start + high]):
        return high
    while high - low > 1:
        middle = (low + high) // 2
        if fits(text[start : start + middle]):
            low = middle
        else:
            high = middle
    return low


def _clip(text: str, fits: Callable[[str], bool]) -> str:
    if fits(text):
        return text
    size = _fitting_length(text, 0, lambda head: fits(f"{head}…"))
    return f"{text[:size]}…" if size else ""


def _cut(
    text: str,
    fits: Callable[[str], bool],
    boundary: re.Pattern[str] = _SENTENCE_BOUNDARY,
    overlap: int = 0,
) -> list[str]:
    """Whole when it fits, else cut at sentence ends, and by length as a last resort.

    A piece cut at a sentence end repeats the ``overlap`` sentences before it.
    """
    if fits(text):
        return [text]
    pieces: list[str] = []
    current: list[str] = []
    for sentence in boundary.split(text):
        if fits("".join([*current, sentence])):
            current.append(sentence)
            continue
        if current:
            pieces.append("".join(current))
            repeated = current[-overlap:] if overlap else []
            if fits("".join([*repeated, sentence])):
                current = [*repeated, sentence]
                continue
        start = 0
        while (size := _fitting_length(sentence, start, fits)) < len(sentence) - start:
            size = max(size, 1)
            pieces.append(sentence[start : start + size])
            start += size
        current = [sentence[start:]]
    pieces.append("".join(current))
    return [piece.strip("\n") for piece in pieces if piece.strip()]


def _block_label(
    title: str,
    identifiers: str,
    headings: Sequence[str],
    limit: int,
    count: Callable[[str], int],
) -> str:
    """The line that opens a chunk: title｜identifiers｜outer > inner heading.

    Outer headings give way first, then the identifiers; the title and the
    nearest heading stay, shortened if they must be.
    """

    def render(title: str, identifiers: str, headings: Sequence[str]) -> str:
        parts = (title, identifiers, " > ".join(headings))
        # People ask about 2025年7月 or 2025年07月, so the label says both.
        return _double_months("｜".join(part for part in parts if part))

    def fits(label: str) -> bool:
        return count(label) <= limit

    nearest = list(headings[-1:])
    for candidate in (
        *(render(title, identifiers, headings[i:]) for i in range(len(headings))),
        render(title, identifiers, nearest),
        render(title, "", nearest),
    ):
        if fits(candidate):
            return candidate
    nearest = [
        _clip(heading, lambda text: count(_double_months(text)) <= limit // 2)
        for heading in nearest
    ]
    return render(
        _clip(title, lambda text: fits(render(text, "", nearest))), "", nearest
    )


@dataclass
class _Section:
    title: str
    identifiers: str
    headings: tuple[str, ...]
    heading: "Block | None"
    blocks: "list[Block]"
    label: str = ""


def _is_shown(heading: str, section: _Section) -> bool:
    """Whether the label of this section, if it has one, has the whole heading."""
    return (
        bool(section.blocks)
        and len(heading) <= len(section.label)
        and _double_months(heading) in section.label
    )


def _block_sections(
    blocks: "Sequence[Block]",
    document_name: str,
    make_label: Callable[[_Section], str],
) -> list[_Section]:
    """One section for each heading, in order, without those that say nothing.

    A heading that no label shows in full becomes text of its section, so a
    heading with nothing under it, or a very long one, can still be found.
    """
    documents: list[list[Block]] = [[]]
    has_body = False
    for block in blocks:
        # As in _title_sections: a second title right after the first is a cover.
        if block.kind == "heading" and block.level == 1 and has_body:
            documents.append([])
            has_body = False
        documents[-1].append(block)
        has_body = has_body or block.kind not in ("heading", "quote")
    if any(block.kind == "heading" and block.level == 1 for block in blocks):
        document_name = ""

    result: list[_Section] = []
    for document in documents:
        title_block = next(
            (b for b in document if b.kind == "heading" and b.level == 1), None
        )
        title = title_block.text if title_block else document_name
        found = dict.fromkeys(
            identifier
            for block in document
            for identifier in _IDENTIFIER.findall(block.text)
        )
        # More than a few identifiers are a list of others, not this document's own.
        identifiers = " ".join(found) if len(found) <= MAX_PASSAGE_IDENTIFIERS else ""
        sections = [_Section(title, identifiers, (), None, [])]
        open_headings: list[Block] = []
        for block in document:
            if block.kind != "heading":
                sections[-1].blocks.append(block)
                continue
            while open_headings and open_headings[-1].level >= block.level:
                open_headings.pop()
            if block is not title_block:
                open_headings.append(block)
            headings = tuple(heading.text for heading in open_headings)
            sections.append(_Section(title, identifiers, headings, block, []))

        for section in sections:
            section.label = make_label(section)
        # From the end: whether each open heading is shown in full from here on.
        shown: dict[tuple[str, ...], bool] = {}
        for section in reversed(sections):
            path = section.headings
            if section.heading and not (
                shown.get(path) or _is_shown(section.heading.text, section)
            ):
                section.blocks.insert(
                    0, replace(section.heading, kind="paragraph", level=0)
                )
            shown = {
                path[:depth]: shown.get(path[:depth], False)
                or _is_shown(path[depth - 1] if depth else title, section)
                for depth in range(len(path) + 1)
            }
        result.extend(section for section in sections if section.blocks)
    return result


@dataclass
class _ColumnNames:
    """What the parts of one table share, so that long names are read only once."""

    header: str
    head_fits: bool | None = None
    # As they open a "column：value" pair; empty until a row needs them.
    names: list[str] = field(default_factory=list)
    short_names: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Part:
    """A block, or the piece of an overlong one that fits in a parent."""

    block: "Block"
    paragraph_end: int
    # The line above the block that its pieces repeat, and the block it is from.
    context: str
    context_block: "Block | None"
    text: str = ""
    # For a table: its number in the document and the range of its data rows.
    table: int = 0
    first_row: int = 0
    last_row: int = 0
    columns: _ColumnNames = field(default_factory=lambda: _ColumnNames(""))

    def page(self, row: int) -> int | None:
        pages = self.block.row_pages
        return pages[row] if row < len(pages) else self.block.page

    def rows(self, first: int, last: int) -> tuple[TableRows, ...]:
        # A table with nothing under its column names has no rows to point at.
        if not self.table or not last:
            return ()
        return (TableRows(self.table, first, last, self.context),)


def _repeated_line(above: "Block", kind: str) -> str:
    """What the block above says about a table or list below it, if it is short."""
    if above.kind != "paragraph":
        return ""
    if kind == "table":
        text = above.text.strip()
        if len(text) > MAX_CONTEXT_CHARS:
            text = text.split("\n")[-1].strip()
    else:
        text = _SENTENCE_BOUNDARY.split(above.text.rstrip())[-1].strip()
        if not text.strip("*_ ").endswith(("：", ":")):
            return ""
    return text if len(text) <= MAX_CONTEXT_CHARS else ""


def _list_items(text: str) -> list[str]:
    items: list[list[str]] = []
    for line in text.split("\n"):
        if items and not LIST_ITEM.match(line):
            items[-1].append(line)
        else:
            items.append([line])
    return ["\n".join(lines) for lines in items]


def _repeated_header(
    lines: Sequence[str], rows: Sequence[Sequence[str]], row: int, room: int
) -> tuple[str, float]:
    """The header of a further part of a table, and how many columns it names.

    Short next to the rows under it, or a few long names above many short rows
    would make the parts of a table far larger than the table.
    """
    limit = max(room // 2, 4 * len(lines[row + 1]))
    if len(lines[0]) + len(lines[1]) < limit:
        return _join(*lines[:2]), inf
    names = rows[0][: max(len(rows[row]), 1)]
    # Beside its name, a column takes three characters of the first line and four
    # of the rule.
    size = max(limit // len(names) - 7, 1)
    short = _table_lines([_shorten_column_names(names, size)])
    return _join(*short), len(names)


def _parent_groups(
    blocks: "Sequence[Block]", max_chars: int, table_numbers: Iterator[int]
) -> list[list[_Part]]:
    """Pack the blocks of one section into parents, cutting only overlong blocks.

    One table row with its column names is never cut, even when it is too long.
    Column names much longer than the rows are whole in the first part only.
    """
    groups: list[list[_Part]] = []
    size = 0

    def add(part: _Part) -> None:
        nonlocal size
        length = len(part.text) + 1
        if not groups or size + length > max_chars:
            groups.append([])
            size = len(part.context)
        groups[-1].append(part)
        size += length

    context = ""
    context_block: Block | None = None
    for index, block in enumerate(blocks):
        above = blocks[index - 1] if index else None
        # Items with blank lines between them are blocks of one list.
        if not (above and above.kind == block.kind == "list"):
            context_block = above if block.kind in ("table", "list") else None
            context = _repeated_line(context_block, block.kind) if context_block else ""
        if not context or len(context) > max_chars // 2:
            context, context_block = "", None
        room = max_chars - len(context) - 1
        if not block.text.strip():
            continue
        # Only code runs over blank lines, so only code spans several paragraphs.
        more = len(split_paragraphs(block.text)) - 1 if block.kind == "code" else 0
        part = _Part(block, block.paragraph + more, context, context_block)
        if block.kind == "table":
            if not any(cell for row in block.rows for cell in row):
                continue
            lines = _table_lines(block.rows)
            first = last = min(1, len(block.rows) - 1)
            header = _join(*lines[:2])
            part = replace(
                part, table=next(table_numbers), columns=_ColumnNames(header)
            )
            named: float = inf
            length = len(header)
            for row in range(1, len(block.rows)):
                length += len(lines[row + 1]) + 1
                if row > first and (length > room or len(block.rows[row]) > named):
                    text = _join(header, *lines[first + 1 : row + 1])
                    add(replace(part, text=text, first_row=first, last_row=last))
                    first = row
                    header, named = _repeated_header(lines, block.rows, row, room)
                    length = len(header) + len(lines[row + 1]) + 1
                last = row
            # Without data rows (first is 0) only the names and the rule are left.
            text = _join(header, *lines[max(first, 1) + 1 :])
            add(replace(part, text=text, first_row=first, last_row=last))
            continue

        def fits(text: str, room: int = room) -> bool:
            return len(text) <= room

        if block.kind != "list":
            boundary = _LINE_BOUNDARY if block.kind == "code" else _SENTENCE_BOUNDARY
            for piece in _cut(block.text, fits, boundary):
                add(replace(part, text=piece))
            continue
        packed = ""
        for item in _list_items(block.text):
            if fits(_join(packed, item)):
                packed = _join(packed, item)
                continue
            if packed:
                add(replace(part, text=packed))
            *full, packed = _cut(item, fits) or [""]
            for piece in full:
                add(replace(part, text=piece))
        if packed:
            add(replace(part, text=packed))
    return groups


@dataclass
class _Packer:
    """Adds pieces to the open chunk while they fit and belong together."""

    limit: int
    count: Callable[[str], int]
    heading_path: tuple[str, ...]
    left: _Allowance
    chunks: list[ChunkText] = field(default_factory=list)
    key: tuple[str, int, int | None] = ("", 0, None)
    lines: list[str] = field(default_factory=list)
    current: ChunkText | None = None

    def fits(self, *parts: str) -> bool:
        return self.count(_join(*parts)) <= self.limit

    def add(
        self,
        head: str,
        text: str,
        part: _Part,
        *,
        row: int = 0,
        repeated: str = "",
        start: int | None = None,
    ) -> None:
        """``head`` is what opens the chunk; ``repeated`` follows it only when a
        new chunk starts here; ``start`` is the first paragraph the text is from.
        """
        page = part.page(row)
        key = (head, part.table, page)
        if self.current and (key != self.key or not self.fits(head, *self.lines, text)):
            self.flush()
        if self.current is None:
            self.key = key
            self.lines = [repeated] if repeated else []
            self.current = ChunkText(
                "",
                part.block.paragraph if start is None else start,
                0,
                page,
                page,
                self.heading_path,
                tables=part.rows(row, row),
            )
        self.lines.append(text)
        self.current = replace(
            self.current,
            paragraph_end=part.paragraph_end,
            block_types=tuple(
                dict.fromkeys((*self.current.block_types, part.block.kind))
            ),
            tables=tuple(replace(rows, row_end=row) for rows in self.current.tables),
            ocr=self.current.ocr or part.block.ocr,
        )

    def flush(self) -> None:
        if self.current:
            content = _join(self.key[0], *self.lines)
            self.chunks.append(replace(self.current, content=content))
            self.left.take(self.chunks[-1])
        self.current = None
        self.lines = []


def _table_units(
    part: _Part, label: str, title_label: str, packer: _Packer
) -> Iterator[tuple[str, str, int]]:
    """(opening, text, row) for each row of a table, or for each piece of a row.

    A row too long to go under its column names is rewritten as "column：value"
    pairs, and every piece of it repeats the first pair.  When even that leaves
    no room, these give way in turn: the caption, the headings, the length of
    the first pair, the length of the column names.
    """
    limit, count, fits = packer.limit, packer.count, packer.fits
    too_long = limit * MAX_TOKEN_CHARS + 1
    rows = part.block.rows
    columns = part.columns
    # The label and the context are the same for every part of the table.
    if columns.head_fits is None:
        columns.head_fits = fits(label, part.context, columns.header)
    if not part.last_row:
        if columns.head_fits:
            yield _join(label, part.context), columns.header, 0
            return
        for piece in _cut(_table_row(rows[0]), lambda text: fits(label, text)):
            yield label, piece, 0
        return

    head = _join(label, part.context, columns.header) if columns.head_fits else ""
    if not columns.names:
        # Only as much of a name as shows that it fits nowhere: rows repeat it.
        columns.names = [f"{name[:too_long]}：" if name else "" for name in rows[0]]

    def shorten_names() -> list[str]:
        size = limit // 4
        while True:
            short = _shorten_column_names(rows[0], size)
            if size <= 4 or all(count(name) <= limit // 4 for name in short):
                return [f"{name}：" if name else "" for name in short]
            size = size * 3 // 4

    def name_of(column: int, short: bool = False) -> str:
        if short and not columns.short_names:
            columns.short_names = shorten_names()
        all_names = columns.short_names if short else columns.names
        return all_names[column] if column < len(all_names) else ""

    for row in range(part.first_row, part.last_row + 1):
        line = _table_row(rows[row])
        if head and fits(head, line):
            yield head, line, row
            continue
        opening = unit = ""
        cells = [cell or "（空）" for cell in rows[row]]
        for column, value in enumerate(cells):
            pair = name_of(column) + value
            if unit and fits(opening, f"{unit}；{pair}"):
                unit = f"{unit}；{pair}"
                continue
            if unit:
                yield opening, unit, row
            first_cell = cells[0][:too_long]
            key = f"{name_of(0)}{first_cell}；" if column else ""
            lead = ""
            for step in range(5):
                opening = (_join(label, part.context), label, title_label)[min(step, 2)]
                if step == 3 and key:
                    name = _shorten_column_name(rows[0][0], limit // 8)
                    key = _clip(
                        f"{name}：{first_cell}" if name else first_cell,
                        lambda text: count(text) <= limit // 4,
                    )
                    key = f"{key}；"
                lead = key + name_of(column, short=step == 4)
                # A long value may be cut, but only where a quarter of the
                # chunk is left for it; a long name or key must shrink first.
                if (
                    step == 4
                    or fits(opening, lead + value)
                    or count(_join(opening, lead)) <= limit * 3 // 4
                ):
                    break
            *full, last = _cut(
                value,
                lambda text, start=(opening, lead): fits(start[0], start[1] + text),
            )
            for piece in full:
                yield opening, lead + piece, row
            unit = lead + last
        if unit:
            yield opening, unit, row


def _child_chunks(
    parts: Sequence[_Part],
    section: _Section,
    title_label: str,
    max_tokens: int,
    count: Callable[[str], int],
    overlap: int,
    left: _Allowance,
) -> list[ChunkText]:
    label = section.label
    path = tuple(
        part[:MAX_PATH_HEADING_CHARS]
        for part in (section.title, *section.headings)
        if part
    )
    packer = _Packer(max_tokens, count, path, left)
    for part in parts:
        above = part.context_block
        if part.table:
            start = None
            for opening, text, row in _table_units(part, label, title_label, packer):
                # A caption alone in the open chunk moves into the table's.
                if (
                    above
                    and packer.lines == [part.context]
                    and packer.key == (label, 0, part.page(row))
                    and opening.startswith(_join(label, part.context))
                ):
                    packer.current = None
                    packer.lines = []
                    start = above.paragraph
                packer.add(opening, text, part, row=row, start=start)
                start = None
            continue
        repeated = part.context
        if count(_join(label, repeated)) > max_tokens * 3 // 4:
            repeated = ""
        is_code = part.block.kind == "code"
        for unit in (
            _list_items(part.text) if part.block.kind == "list" else [part.text]
        ):
            for piece in _cut(
                unit,
                lambda text, repeated=repeated: packer.fits(label, repeated, text),
                _LINE_BOUNDARY if is_code else _SENTENCE_BOUNDARY,
                overlap,
            ):
                packer.add(label, piece, part, repeated=repeated)
    packer.flush()
    return packer.chunks


def _parent_chunk(
    parts: Sequence[_Part], label: str, heading_path: tuple[str, ...]
) -> ChunkText:
    first, last = parts[0], parts[-1]
    return ChunkText(
        _join(label, first.context, *(part.text for part in parts)),
        first.block.paragraph,
        last.paragraph_end,
        first.page(first.first_row),
        last.page(last.last_row),
        heading_path,
        tuple(dict.fromkeys(part.block.kind for part in parts)),
        tuple(
            rows for part in parts for rows in part.rows(part.first_row, part.last_row)
        ),
        any(part.block.ocr for part in parts),
    )


def _quick_count(count: Callable[[str], int], max_chars: int) -> Callable[[str], int]:
    return lambda text: len(text) if len(text) > max_chars else count(text)


def chunk_blocks(
    blocks: "Sequence[Block]",
    *,
    document_name: str,
    max_tokens: int,
    count: Callable[[str], int],
    parent_chars: int,
    overlap_sentences: int = 0,
    char_limit: int | None = None,
) -> tuple[list[ChunkText], list[ChunkText]]:
    """Split a parsed document into (children to search, parents to read).

    ``count`` measures a child as the embedding model does, label included, and
    no child is longer than ``max_tokens``.  A parent is a whole section, or a
    part of about ``parent_chars`` characters of a long one.  A child belongs to
    one parent at most: a parent that would only repeat its single child is not
    returned.  A child never spans two sections or two pages.  With ``char_limit``,
    raises DocumentTooLargeError once the children, or the parents, hold more
    characters than that, their headings included, or are more than MAX_PASSAGES.
    """
    if min(max_tokens, parent_chars) < MIN_BLOCK_CHUNK_TOKENS or overlap_sentences < 0:
        raise ValueError("block chunk bounds are invalid")
    count = _quick_count(count, max_tokens * MAX_TOKEN_CHARS)

    # What is longer never fits in a label, so its end is not worth reading.
    longest = max(max_tokens * MAX_TOKEN_CHARS, parent_chars) + 1

    def label_for(section: _Section, limit: int, count: Callable[[str], int]) -> str:
        title, identifiers, *headings = (
            text[:longest]
            for text in (section.title, section.identifiers, *section.headings)
        )
        return _block_label(title, identifiers, headings, limit // 3, count)

    children: list[ChunkText] = []
    parents: list[ChunkText] = []
    limits = (inf, inf) if char_limit is None else (char_limit, MAX_PASSAGES)
    children_left, parents_left = _Allowance(*limits), _Allowance(*limits)
    table_numbers = counter(1)
    for section in _block_sections(
        blocks, document_name, lambda section: label_for(section, max_tokens, count)
    ):
        title_label = _block_label(
            section.title[:longest], "", (), max_tokens // 3, count
        )
        parent_label = label_for(section, parent_chars, len)
        room = parent_chars - len(parent_label) - 1
        groups = _parent_groups(section.blocks, room, table_numbers)
        cut = partial(
            _child_chunks,
            section=section,
            title_label=title_label,
            max_tokens=max_tokens,
            count=count,
            overlap=overlap_sentences,
            left=children_left,
        )
        children_of = [cut(parts) for parts in groups]
        if (
            groups
            and section.heading
            and section.headings
            and not any(
                piece.content.startswith(section.label)
                for pieces in children_of
                for piece in pieces
            )
        ):
            # Every piece is of a table that gave up its headings for room, so
            # the heading becomes text, which always keeps the full label.
            heading = replace(section.heading, kind="paragraph", level=0)
            part = _Part(heading, heading.paragraph, "", None, heading.text)
            groups[0] = [part, *groups[0]]
            children_left.give_back(children_of[0])
            children_of[0] = cut(groups[0])
        for parts, pieces in zip(groups, children_of):
            parent = _parent_chunk(parts, parent_label, pieces[0].heading_path)
            if len(pieces) == 1 and (
                pieces[0].content.removeprefix(section.label)
                == parent.content.removeprefix(parent_label)
            ):
                children.extend(pieces)
                continue
            children.extend(
                replace(piece, parent_index=len(parents)) for piece in pieces
            )
            parents.append(parent)
            parents_left.take(parent)
    return children, parents


def chunk_text_for_strategy(content: str, strategy: str) -> list[ChunkText]:
    """Return a deterministic, named chunk representation for one strategy."""
    if strategy == PARAGRAPH_CHUNK_STRATEGY:
        return chunk_text_with_metadata(content)
    if strategy == SLIDING_WINDOW_CHUNK_STRATEGY:
        return chunk_text_with_sliding_window(content)
    if strategy == PASSAGE_CHUNK_STRATEGY:
        return chunk_text_with_passages(content)
    raise ValueError(f"unsupported chunk strategy: {strategy}")


# 与 file 命令的文本字符表一致：制表符、换页符、ESC 等会出现在正常文本里，不算二进制。
_BINARY_CONTROL_RE = re.compile(r"[\x00-\x06\x10-\x19\x1c-\x1f]")


def read_utf8_text_file(file_path: Path) -> str:
    """读取 UTF-8（含可选 BOM）纯文本，拒绝含二进制控制符或 PDF 头的文件。"""
    content = file_path.read_text(encoding="utf-8-sig")
    if _BINARY_CONTROL_RE.search(content):
        raise ValueError("file contains binary control characters")
    if content.lstrip().startswith("%PDF-"):
        raise ValueError("PDF content is not supported as plain text")
    return content


def page_paragraph_groups(
    pages: Iterable[tuple[int | None, str]], max_tokens: int = 512
) -> list[ChunkText]:
    """Group (page number, text) by page; paragraph numbers count across pages."""
    groups: list[ChunkText] = []
    for page_number, text in pages:
        offset = groups[-1].paragraph_end if groups else 0
        groups.extend(
            replace(
                group,
                paragraph_start=group.paragraph_start + offset,
                paragraph_end=group.paragraph_end + offset,
                page_number=page_number,
            )
            for group in paragraph_groups(text, max_tokens=max_tokens)
        )
    return groups


def file_paragraph_groups(
    file_path: Path, *, max_tokens: int = 512, pdf_pages: list[str] | None = None
) -> list[ChunkText]:
    """读取文件并按段落分组，保留超长段落原文；PDF 已读出各页文字时用 pdf_pages 传入。"""
    if file_path.suffix.lower() == ".pdf" and is_pdf_file_header(file_path):
        if pdf_pages is None:
            pdf_pages = extract_pdf_pages(file_path)
        return page_paragraph_groups(
            enumerate(pdf_pages, start=1), max_tokens=max_tokens
        )
    if file_path.suffix.lower() in HTML_EXTENSIONS:
        return paragraph_groups(extract_html_text(file_path), max_tokens=max_tokens)
    if file_path.suffix.lower() == DOCX_EXTENSION:
        return paragraph_groups(extract_docx_text(file_path), max_tokens=max_tokens)
    return paragraph_groups(read_utf8_text_file(file_path), max_tokens=max_tokens)


def chunk_file(
    file_path: Path, *, include_metadata: bool = False
) -> list[str] | list[ChunkText]:
    """读取文件并分块。"""
    chunks = split_paragraph_groups(file_paragraph_groups(file_path))
    if not include_metadata:
        return [chunk.content for chunk in chunks]
    return chunks
