import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from app.utils.pdf_text import extract_pdf_pages, is_pdf_file_header

PARAGRAPH_CHUNK_STRATEGY = "paragraph_v1"
SLIDING_WINDOW_CHUNK_STRATEGY = "sliding_window_v1"
PASSAGE_CHUNK_STRATEGY = "passage_v1"
SUPPORTED_CHUNK_STRATEGIES = frozenset(
    {PARAGRAPH_CHUNK_STRATEGY, SLIDING_WINDOW_CHUNK_STRATEGY, PASSAGE_CHUNK_STRATEGY}
)


@dataclass(frozen=True)
class ChunkText:
    """Extracted text plus the original paragraph range (one-based)."""

    content: str
    paragraph_start: int
    paragraph_end: int
    page_number: int | None = None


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
        return max(
            (
                index
                for index, start in enumerate(paragraph_starts, start=1)
                if start <= position
            ),
            default=1,
        )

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
_CELL_BORDER = re.compile(r"(?<!\\)\|")
_IDENTIFIER = re.compile(r"[A-Z]{2,}-\d[\dA-Z-]*")
_SENTENCE_END = re.compile(r"(?<=[。！？；;])")
_PADDED_MONTH = re.compile(r"(\d{4}年)0(\d月)")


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


def _split_line(line: str, max_chars: int) -> list[str]:
    """Keep a line whole when it fits; otherwise cut at sentence ends, then by length."""
    if len(line) <= max_chars:
        return [line]
    pieces: list[str] = []
    for sentence in _SENTENCE_END.split(line):
        while len(sentence) > max_chars:
            pieces.append(sentence[:max_chars])
            sentence = sentence[max_chars:]
        if sentence.strip():
            pieces.append(sentence)
    return pieces


def _table_cells(line: str) -> list[str]:
    """The cells of one Markdown table row; an escaped pipe stays inside its cell."""
    cells = _CELL_BORDER.split(line)[1:]
    if cells and not cells[-1].strip():
        cells.pop()
    return [cell.strip() for cell in cells]


def _shorten_column_name(name: str, max_chars: int, suffix: str = "") -> str:
    limit = max_chars - len(suffix)
    if limit <= 1:
        return suffix[-max_chars:]
    if len(name) <= limit:
        return f"{name}{suffix}"
    head = (limit - 1) // 2
    tail = limit - 1 - head
    return f"{name[:head]}…{name[-tail:]}{suffix}"


def _column_names(header_line: str) -> list[str]:
    """Shorten long column names while keeping both ends; number any that collide."""
    raw_names = _table_cells(header_line)
    short_names = [
        _shorten_column_name(name, MAX_PASSAGE_COLUMN_CHARS) for name in raw_names
    ]
    counts = Counter(name for name in short_names if name)
    return [
        _shorten_column_name(raw, MAX_PASSAGE_COLUMN_CHARS, f"（第{index}列）")
        if short and counts[short] > 1
        else short
        for index, (raw, short) in enumerate(zip(raw_names, short_names), start=1)
    ]


def _labelled_rows(lines: list[str], max_chars: int) -> list[str]:
    """Each table row as "column：value" pairs that make sense without the header.

    A row that needs several units repeats its first pair in each, so a value is
    never separated from its column or from the row it belongs to.
    """
    names = _column_names(lines[0])
    # Without a separator line the second line is data, and the first may be a
    # title rather than column names, so it is also kept as text.
    has_separator = not lines[1].strip("|:- \t")
    rows = lines[2:] if has_separator else lines[1:]
    units = [] if has_separator else _split_line(lines[0], max_chars)
    for row in rows:
        if not row.startswith("|"):
            units.extend(_split_line(row, max_chars))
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
                    units.append(unit)
                    unit = f"{key}；{pair}"
        if unit:
            units.append(unit)
    return units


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


def _is_next_header(lines: list[str], start: int, index: int) -> bool:
    """Whether a row of the table at ``start`` is the header of another table.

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
    header = _table_cells(lines[start])
    separator_width = len(_table_cells(lines[index + 1]))
    return (
        _named_width(cells) == separator_width != _named_width(header)
        or _holds_amount(header)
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
            while (
                end < len(lines)
                and lines[end].startswith("|")
                and not _is_next_header(lines, index, end)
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
) -> tuple[list[str], str]:
    """The units to pack, and the header a table's pieces must each repeat."""
    if overlong and len(lines) == 2:
        # A header with no rows under it, or two title rows: keep them as text.
        return [piece for line in lines for piece in _split_line(line, max_chars)], ""
    is_table = len(lines) >= 2 and all(line.startswith("|") for line in lines[:2])
    header = "\n".join(lines[:2]) if is_table else ""
    rows = lines[2:] if is_table else lines
    limit = max_chars - len(header) - 1 if header else max_chars
    if header and overlong and any(len(row) > limit for row in rows):
        return _labelled_rows(lines, max_chars), ""
    return [
        piece for line in rows for piece in _split_line(line, max(limit, 1))
    ], header


def _section_passages(
    section: list[tuple[int, str]],
    max_chars: int,
    default_title: str,
    pages: Sequence[int | None],
) -> list[ChunkText]:
    title, identifiers = _section_context(section, default_title)
    chunks: list[ChunkText] = []
    heading = ""
    table_header = ""
    buffer: list[str] = []
    start = end = 0

    def flush() -> None:
        if not buffer:
            return
        # Under the title with no section yet, the heading is the title itself.
        parts = (title, identifiers, "" if heading == title else heading)
        label = "｜".join(part for part in parts if part)
        # People ask about 2025年7月 or 2025年07月, so the label says both.
        label = _PADDED_MONTH.sub(r"\1\2（\g<0>）", label)
        body = "\n".join(([table_header] if table_header else []) + buffer)
        chunks.append(
            ChunkText(
                f"{label}\n{body}" if label else body, start, end, pages[start - 1]
            )
        )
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
    return chunks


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
    uses ``document_name``.  ``pages`` is the page number of each paragraph.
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
    return [
        chunk
        for section in _title_sections(paragraphs)
        for chunk in _section_passages(
            section, max_chars, document_name, resolved_pages
        )
    ]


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


def _page_paragraph_groups(pages: list[str], max_tokens: int = 512) -> list[ChunkText]:
    """Group page by page; paragraph numbers keep counting across pages."""
    groups: list[ChunkText] = []
    for page_number, text in enumerate(pages, start=1):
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


def _chunk_pages(pages: list[str]) -> list[ChunkText]:
    """Chunk page by page; paragraph numbers keep counting across pages."""
    return split_paragraph_groups(_page_paragraph_groups(pages))


def file_paragraph_groups(file_path: Path, *, max_tokens: int = 512) -> list[ChunkText]:
    """读取文件并按段落分组，保留超长段落原文。"""
    if file_path.suffix.lower() == ".pdf" and is_pdf_file_header(file_path):
        return _page_paragraph_groups(
            extract_pdf_pages(file_path), max_tokens=max_tokens
        )
    return paragraph_groups(read_utf8_text_file(file_path), max_tokens=max_tokens)


def chunk_file(
    file_path: Path, *, include_metadata: bool = False
) -> list[str] | list[ChunkText]:
    """读取文件并分块。"""
    chunks = split_paragraph_groups(file_paragraph_groups(file_path))
    if not include_metadata:
        return [chunk.content for chunk in chunks]
    return chunks
