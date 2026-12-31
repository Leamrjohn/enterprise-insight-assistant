"""A Word file (.docx) as Markdown: the text stored as documents.content.

The file is untrusted.  It is read by this file run as a child process
(``python -I docx_blocks.py file.docx``) with time, memory and size limits, so only
the standard library may be imported at the top.  Nothing is ever fetched or run:
links, pictures, embedded files and field codes are dropped, and a file with macros
or a document type declaration is refused.

Word files have no fixed pages, so nothing here has a page number.  Known limits:
page headers and footers, comments, charts and symbols from a symbol font (such as
a ticked box) are not read, a formula is only marked, and text hidden by its color
or size is kept.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import sys
from collections.abc import Iterator
from itertools import takewhile
from pathlib import Path
from typing import Any, NamedTuple
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

DOCX_EXTENSION = ".docx"
DOCX_EXTRACT_TIMEOUT_SECONDS = 60
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_MEMORY_BYTES = 2 * 1024**3
# The same as for an .xlsx (input_artifacts/processing/parser.py).
MAX_ARCHIVE_ENTRIES = 10_000
MAX_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
# Far above a real document: it takes memory even where it holds no text.
MAX_ELEMENTS = 2_000_000
MAX_DEPTH = 256
# The same as for a web page; cells are counted with merged cells filled in.
MAX_CHARS = 10_000_000
MAX_OUTPUT_BYTES = 4 * MAX_CHARS
MAX_TABLE_CELLS = 20_000
MAX_TABLE_COLUMNS = 100
MAX_REPEATED_CELL_CHARS = 200
SAME_AS_ABOVE = "（同上）"
FORMULA = "（公式）"

DOCX_LIMIT_REASONS = frozenset(
    {
        "docx_file_budget_exceeded",
        "docx_archive_budget_exceeded",
        "docx_nesting_budget_exceeded",
        "docx_table_budget_exceeded",
        "docx_text_budget_exceeded",
        "docx_timeout",
    }
)
_KNOWN_ERROR_CODES = DOCX_LIMIT_REASONS | {
    "docx_embedded_document",
    "docx_encrypted",
    "docx_macros",
    "docx_structure_invalid",
}

_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_W = f"{{{_NS['w']}}}"
_VAL = f"{_W}val"
# What some elements inside a line of text read as.
_TEXT = {
    f"{_W}tab": " ",
    f"{_W}ptab": " ",
    f"{_W}br": "\n",
    f"{_W}cr": "\n",
    f"{_W}noBreakHyphen": "-",
    "{http://schemas.openxmlformats.org/officeDocument/2006/math}oMath": FORMULA,
}
# Settings, deleted text, the second copy of a text box, the reading above a character.
_DROPPED = {
    f"{_W}pPr",
    f"{_W}del",
    f"{_W}moveFrom",
    "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback",
    f"{_W}rt",
}
# Content controls around whole rows or cells.
_WRAPPERS = {f"{_W}sdt", f"{_W}sdtContent", f"{_W}customXml"}
_HEADING_NAME = re.compile(r"(?:heading|标题) ?([1-9])", re.IGNORECASE)
_CONTENTS_NAME = re.compile(r"toc ?[1-9]", re.IGNORECASE)
_CHINESE_FORMATS = {
    "chineseCounting",
    "chineseCountingThousand",
    "japaneseCounting",
    "taiwaneseCounting",
    "taiwaneseCountingThousand",
}


class DocxTextError(ValueError):
    """Reading a Word file failed with a stable machine-readable reason code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _TreeBuilder(ElementTree.TreeBuilder):
    """Refuses, while the XML is read, what could grow or nest without end."""

    def __init__(self) -> None:
        super().__init__()
        self._elements = 0
        self._depth = 0

    def doctype(self, *_args: Any) -> None:
        # Word never writes one, and only it can declare entities.
        raise DocxTextError("docx_structure_invalid")

    def start(self, tag: Any, attrs: Any, /) -> Any:
        self._elements += 1
        self._depth += 1
        if self._elements > MAX_ELEMENTS:
            raise DocxTextError("docx_text_budget_exceeded")
        if self._depth > MAX_DEPTH:
            raise DocxTextError("docx_nesting_budget_exceeded")
        return super().start(tag, attrs)

    def end(self, tag: Any, /) -> Any:
        self._depth -= 1
        return super().end(tag)


def _parse(archive: ZipFile, name: str) -> Any:
    with archive.open(name) as part:
        parser = ElementTree.XMLParser(target=_TreeBuilder())
        return ElementTree.parse(part, parser).getroot()


def _related(archive: ZipFile, part: str) -> dict[str, str]:
    """Kind -> name of the parts this one refers to, but not of what is outside."""
    folder, name = posixpath.split(part)
    relationships = posixpath.join(folder, "_rels", f"{name}.rels")
    if relationships not in archive.NameToInfo:
        return {}
    related: dict[str, str] = {}
    for relationship in _parse(archive, relationships):
        if relationship.get("TargetMode") != "External":
            kind = relationship.get("Type", "").rsplit("/", 1)[-1]
            target = posixpath.join("/", folder, relationship.get("Target", ""))
            related[kind] = posixpath.normpath(target).lstrip("/")
    return related


class _Style(NamedTuple):
    """What a style says, or the styles it is based on where it says nothing."""

    ids: tuple[str, ...]
    level: int  # of a heading, else 0
    is_contents: bool
    hidden: bool | None
    num_id: str | None
    depth: str | None


class _Level(NamedTuple):
    format: str
    text: str
    start: int
    style: str | None
    legal: bool  # numbers of the levels above are written as digits
    restarts: bool


def _value(element: Any, path: str) -> str | None:
    found = element.find(path, _NS)
    return None if found is None else found.get(_VAL)


def _flag(element: Any, path: str) -> bool | None:
    found = element.find(path, _NS)
    return None if found is None else found.get(_VAL) not in ("0", "false", "off")


def _children(element: Any, tag: str) -> Iterator[Any]:
    for child in element:
        if child.tag == tag:
            yield child
        elif child.tag in _WRAPPERS:
            yield from _children(child, tag)


def _outline_level(value: str) -> int:
    """Outline levels count from 0; 9 is body text.  Markdown has six levels."""
    level = int(value) + 1
    return min(level, 6) if 0 < level < 10 else 0


def _chinese(number: int) -> str:
    text = "".join(
        "零一二三四五六七八九"[int(digit)] + (unit if digit != "0" else "")
        for digit, unit in zip(f"{number:04}", ("千", "百", "十", ""))
    )
    text = re.sub("零+", "零", text).strip("零")
    return text[1:] if text.startswith("一十") else text


def _roman(number: int) -> str:
    text = ""
    values = (1000, 900, 500, 400, 100, 90, 50, 40, 10, 9, 5, 4, 1)
    signs = ("M", "CM", "D", "CD", "C", "XC", "L", "XL", "X", "IX", "V", "IV", "I")
    for value, sign in zip(values, signs):
        text += sign * (number // value)
        number %= value
    return text


def _format_number(number: int, name: str) -> str:
    """The number as Word shows it; as digits in a format not known here."""
    text = str(number)
    if name == "none":
        text = ""
    elif not 0 < number < 10_000:
        pass
    elif name in _CHINESE_FORMATS:
        text = _chinese(number)
    elif name in ("lowerLetter", "upperLetter"):
        text = chr(ord("a") + (number - 1) % 26) * ((number - 1) // 26 + 1)
    elif name in ("lowerRoman", "upperRoman"):
        text = _roman(number).lower()
    elif name.startswith("decimalEnclosedCircle") and number <= 20:
        text = chr(ord("①") + number - 1)
    elif name == "decimalZero":
        text = f"{number:02}"
    return text.upper() if name.startswith("upper") else text


class _Numbering:
    """The numbers Word shows before headings and list items but keeps elsewhere."""

    def __init__(self, root: Any | None) -> None:
        self._nums: dict[str, Any] = {}
        self._abstracts: dict[str, Any] = {}
        if root is not None:
            self._nums = {
                num.get(f"{_W}numId"): num for num in root.iterfind("w:num", _NS)
            }
            self._abstracts = {
                abstract.get(f"{_W}abstractNumId"): abstract
                for abstract in root.iterfind("w:abstractNum", _NS)
            }
        self._levels: dict[str, dict[int, _Level]] = {}
        # Lists of one abstract definition count on together.
        self._counts: dict[str | None, dict[int, int]] = {}

    def _read_levels(self, num: Any, abstract: Any | None) -> dict[int, _Level]:
        levels: dict[int, Any] = {}
        starts: dict[int, str] = {}
        if abstract is not None:
            for level in abstract.iterfind("w:lvl", _NS):
                levels[int(level.get(f"{_W}ilvl"))] = level
        for override in num.iterfind("w:lvlOverride", _NS):
            depth = int(override.get(f"{_W}ilvl"))
            if (level := override.find("w:lvl", _NS)) is not None:
                levels[depth] = level
            if start := _value(override, "w:startOverride"):
                starts[depth] = start
        return {
            depth: _Level(
                format=_value(level, "w:numFmt") or "decimal",
                text=_value(level, "w:lvlText") or "",
                start=int(starts.get(depth) or _value(level, "w:start") or 0),
                style=_value(level, "w:pStyle"),
                legal=bool(_flag(level, "w:isLgl")),
                restarts=depth in starts,
            )
            for depth, level in levels.items()
        }

    def label(self, num_id: str, depth: str | None, style: _Style) -> tuple[str, int]:
        """What stands before the next paragraph of this list, and how deep it is.

        "-" for a bullet, "" for nothing.
        """
        num = self._nums.get(num_id)
        if num is None:
            return "", 0
        abstract_id = _value(num, "w:abstractNumId")
        counts = self._counts.setdefault(abstract_id, {})
        if num_id not in self._levels:
            abstract = self._abstracts.get(abstract_id or "")
            self._levels[num_id] = self._read_levels(num, abstract)
            for at, level in self._levels[num_id].items():
                if level.restarts:
                    counts.pop(at, None)
        levels = self._levels[num_id]
        if depth is not None:
            at = int(depth)
        else:
            linked = (at for at, level in levels.items() if level.style in style.ids)
            at = next(linked, int(style.depth or 0))
        if at not in levels:
            return "-", 0
        counts[at] = counts.get(at, levels[at].start - 1) + 1
        for deeper in [other for other in counts if other > at]:
            del counts[deeper]
        if levels[at].format == "bullet":
            return "-", at

        def number(match: re.Match[str]) -> str:
            above = int(match[1]) - 1
            if above not in levels:
                return ""
            name = levels[above].format
            if levels[at].legal and above != at:
                name = "decimal"
            return _format_number(counts.get(above, levels[above].start), name)

        return re.sub("%([1-9])", number, levels[at].text).strip(), at


class _Reader:
    """Reads the body in order into (kind, text): heading, paragraph, list, table."""

    def __init__(self, archive: ZipFile, main_part: str) -> None:
        parts = _related(archive, main_part)
        if "vbaProject" in parts:
            raise DocxTextError("docx_macros")
        roots = {
            kind: _parse(archive, parts[kind])
            for kind in ("styles", "numbering", "footnotes", "endnotes")
            if kind in parts
        }
        self._styles = {
            style.get(f"{_W}styleId"): style
            for style in roots.get("styles", ())
            if style.tag == f"{_W}style"
        }
        self._default_style = next(
            (
                style_id
                for style_id, style in self._styles.items()
                if style.get(f"{_W}default") in ("1", "true", "on")
                and style.get(f"{_W}type") == "paragraph"
            ),
            None,
        )
        self._read_styles: dict[str | None, _Style] = {}
        self._numbering = _Numbering(roots.get("numbering"))
        self._notes = {
            (f"{_W}{kind}Reference", note.get(f"{_W}id")): note
            for kind in ("footnote", "endnote")
            for note in roots.get(f"{kind}s", ())
        }
        self._chars = 0
        self._cells = 0

    def _spend(self, *, chars: int = 0, cells: int = 0) -> None:
        self._chars += chars
        self._cells += cells
        if self._chars > MAX_CHARS:
            raise DocxTextError("docx_text_budget_exceeded")
        if self._cells > MAX_TABLE_CELLS:
            raise DocxTextError("docx_table_budget_exceeded")

    def _style(self, style_id: str | None) -> _Style:
        if style_id not in self._read_styles:
            chain: dict[str, Any] = {}
            current = style_id or ""
            # A style may be based on itself in a broken file.
            while current in self._styles and current not in chain:
                chain[current] = self._styles[current]
                current = _value(chain[current], "w:basedOn") or ""
            level: int | None = None
            hidden: bool | None = None
            num_id = depth = None
            for style in chain.values():
                name = _value(style, "w:name") or ""
                outline = _value(style, "w:pPr/w:outlineLvl")
                if level is None and outline is not None:
                    level = _outline_level(outline)
                elif level is None and (match := _HEADING_NAME.fullmatch(name)):
                    level = min(int(match[1]), 6)
                elif level is None and name.lower() == "title":
                    level = 1
                if hidden is None:
                    hidden = _flag(style, "w:rPr/w:vanish")
                num_id = num_id or _value(style, "w:pPr/w:numPr/w:numId")
                depth = depth or _value(style, "w:pPr/w:numPr/w:ilvl")
            own_name = _value(chain[style_id], "w:name") if style_id in chain else ""
            self._read_styles[style_id] = _Style(
                ids=tuple(chain),
                level=level or 0,
                is_contents=bool(_CONTENTS_NAME.fullmatch(own_name or "")),
                hidden=hidden,
                num_id=num_id,
                depth=depth,
            )
        return self._read_styles[style_id]

    def _is_hidden(self, run: Any, paragraph: _Style) -> bool:
        hidden = _flag(run, "w:rPr/w:vanish")
        if hidden is None:
            hidden = self._style(_value(run, "w:rPr/w:rStyle")).hidden
        return bool(paragraph.hidden if hidden is None else hidden)

    def _text(self, element: Any, style: _Style, apart: list[Any]) -> Iterator[str]:
        """The visible text; text boxes and notes in it are put in ``apart``."""
        for child in element:
            tag = child.tag
            if tag == f"{_W}t":
                yield child.text or ""
            elif tag in _TEXT:
                yield _TEXT[tag]
            elif tag in _DROPPED or (tag == f"{_W}r" and self._is_hidden(child, style)):
                continue
            elif tag == f"{_W}txbxContent":
                apart.append(child)
            elif (tag, child.get(f"{_W}id")) in self._notes:
                # Taken out: a note that refers to itself must not be read forever.
                apart.append(self._notes.pop((tag, child.get(f"{_W}id"))))
            else:
                yield from self._text(child, style, apart)

    def _paragraph(self, paragraph: Any) -> Iterator[tuple[str, str]]:
        style = self._style(_value(paragraph, "w:pPr/w:pStyle") or self._default_style)
        apart: list[Any] = []
        text = "".join(self._text(paragraph, style, apart))
        lines = [" ".join(line.split()) for line in text.split("\n")]
        lines = [line for line in lines if line]
        num_id = _value(paragraph, "w:pPr/w:numPr/w:numId") or style.num_id
        label, depth = "", 0
        # An empty item has a number too, but not one whose paragraph was deleted.
        if num_id and (lines or paragraph.find("w:pPr/w:rPr/w:del", _NS) is None):
            depth_here = _value(paragraph, "w:pPr/w:numPr/w:ilvl")
            label, depth = self._numbering.label(num_id, depth_here, style)
        outline = _value(paragraph, "w:pPr/w:outlineLvl")
        level = style.level if outline is None else _outline_level(outline)
        if lines and not style.is_contents:
            if level:
                words = [label, *lines] if label != "-" else lines
                piece = ("heading", f"{'#' * level} {' '.join(filter(None, words))}")
            elif label:
                indent = "  " * depth
                blank = f"\n{indent}{' ' * (len(label) + 1)}"
                piece = ("list", f"{indent}{label} {blank.join(lines)}")
            else:
                piece = ("paragraph", "\n".join(lines))
            self._spend(chars=len(piece[1]))
            yield piece
        for box in apart:
            yield from self.read(box)

    def _table(self, table: Any) -> Iterator[tuple[str, str]]:
        # Of each row: its text in every column, its number of cells, is it a header.
        rows: list[tuple[dict[int, str], int, bool]] = []
        pieces: list[tuple[str, str]] = []
        starts: set[int] = set()
        # Column -> the text of the merged cell above that goes on below.
        merged: dict[int, str] = {}
        for row in _children(table, f"{_W}tr"):
            if (
                _flag(row, "w:trPr/w:hidden")
                or row.find("w:trPr/w:del", _NS) is not None
            ):
                continue
            above, merged = merged, {}
            line: dict[int, str] = {}
            column = max(int(_value(row, "w:trPr/w:gridBefore") or 0), 0)
            cells = list(_children(row, f"{_W}tc"))
            for cell in cells:
                span = max(int(_value(cell, "w:tcPr/w:gridSpan") or 1), 1)
                merge = cell.find("w:tcPr/w:vMerge", _NS)
                if merge is not None and merge.get(_VAL) != "restart":
                    goes_on = column in above
                else:
                    goes_on = False
                if goes_on:
                    text = above[column]
                else:
                    inside = list(self.read(cell))
                    pieces += inside
                    text = " ".join(
                        part.strip().removeprefix("- ") for _, part in inside
                    )
                    text = " ".join(text.split()).replace("|", "\\|")
                repeated = (
                    text if len(text) <= MAX_REPEATED_CELL_CHARS else SAME_AS_ABOVE
                )
                starts.add(column)
                for covered in range(column, column + span):
                    if covered >= MAX_TABLE_COLUMNS:
                        raise DocxTextError("docx_table_budget_exceeded")
                    line[covered] = text if covered == column else repeated
                    self._spend(cells=1, chars=len(line[covered]))
                    if merge is not None:
                        merged[covered] = repeated
                column += span
            # A row of nothing, or of dashes only, would read as a Markdown rule.
            if any(text.strip("|:- ") for text in line.values()):
                is_header = _flag(row, "w:trPr/w:tblHeader")
                rows.append((line, len(cells), bool(is_header)))
        # One column, or a heading or a table in a cell: it arranges the page.
        if len(starts) < 2 or any(kind in ("heading", "table") for kind, _ in pieces):
            yield from pieces
            return
        # One cell across the first row names the table, not its columns.
        while len(rows) > 1 and rows[0][1] == 1:
            yield "paragraph", next(iter(rows.pop(0)[0].values()))
        if not rows:
            return
        # Where no cell starts, a column would only repeat the one before it.
        texts = [[line.get(at, "") for at in sorted(starts)] for line, _, _ in rows]
        count = len(list(takewhile(bool, (is_header for _, _, is_header in rows))))
        if count in (0, len(rows)):
            count = 1
        names = ["/".join(dict.fromkeys(filter(None, c))) for c in zip(*texts[:count])]
        table_lines = [f"| {' | '.join(row)} |" for row in [names, *texts[count:]]]
        table_lines.insert(1, "|" + "---|" * len(names))
        yield "table", "\n".join(table_lines)

    def read(self, container: Any) -> Iterator[tuple[str, str]]:
        for child in container:
            if child.tag == f"{_W}p":
                yield from self._paragraph(child)
            elif child.tag == f"{_W}tbl":
                yield from self._table(child)
            elif child.tag == f"{_W}altChunk":
                # A whole file of another format: refused, not imported without it.
                raise DocxTextError("docx_embedded_document")
            elif child.tag not in _DROPPED:
                yield from self.read(child)


def _check_archive(path: str) -> None:
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise DocxTextError("docx_file_budget_exceeded")
    try:
        with ZipFile(path) as archive:
            entries = archive.infolist()
    # A file with a password is no zip file either.
    except BadZipFile as exc:
        raise DocxTextError("docx_structure_invalid") from exc
    if any(entry.flag_bits & 0x1 for entry in entries):
        raise DocxTextError("docx_encrypted")
    unpacked = sum(entry.file_size for entry in entries)
    packed = sum(entry.compress_size for entry in entries)
    if (
        len(entries) > MAX_ARCHIVE_ENTRIES
        or unpacked > MAX_UNCOMPRESSED_BYTES
        or unpacked > packed * MAX_COMPRESSION_RATIO
    ):
        raise DocxTextError("docx_archive_budget_exceeded")
    if any(entry.filename.lower().endswith("vbaproject.bin") for entry in entries):
        raise DocxTextError("docx_macros")


def _read_pieces(path: str) -> list[tuple[str, str]]:
    with ZipFile(path) as archive:
        main_part = _related(archive, "")["officeDocument"]
        reader = _Reader(archive, main_part)
        body = _parse(archive, main_part).find("w:body", _NS)
        if body is None:
            raise DocxTextError("docx_structure_invalid")
        return list(reader.read(body))


def extract_docx_text(
    file_path: Path, *, timeout_seconds: float = DOCX_EXTRACT_TIMEOUT_SECONDS
) -> str:
    """The file as Markdown, read in an isolated subprocess with a hard timeout."""
    from app.core.text import strip_invisible_chars
    from app.utils.child_process import (
        ChildOutputError,
        ChildTimeoutError,
        run_isolated,
    )
    from app.utils.document_chunk import LIST_ITEM
    from app.utils.html_blocks import _markdown, _Piece

    try:
        exit_code, output = run_isolated(
            Path(__file__),
            file_path,
            timeout_seconds=timeout_seconds,
            max_output_bytes=MAX_OUTPUT_BYTES,
        )
    except ChildTimeoutError as exc:
        raise DocxTextError("docx_timeout") from exc
    except ChildOutputError as exc:
        raise DocxTextError("docx_text_budget_exceeded") from exc
    if exit_code != 0:
        reason = output[:100].decode("ascii", errors="replace")
        known = reason in _KNOWN_ERROR_CODES
        raise DocxTextError(reason if known else "docx_structure_invalid")
    pieces: list[_Piece] = []
    for kind, text in json.loads(output):
        text = strip_invisible_chars(text)
        # "第三条" and "3.2" are numbered paragraphs, not items of a Markdown list.
        if kind == "list" and not LIST_ITEM.match(text):
            kind = "paragraph"
            text = "\n".join(line.strip() for line in text.split("\n"))
        if text.strip():
            pieces.append(_Piece(kind, text, False, False))
    markdown = _markdown(pieces)
    if len(markdown) > MAX_CHARS:  # with the marks and blank lines Markdown adds
        raise DocxTextError("docx_text_budget_exceeded")
    if not markdown:
        raise DocxTextError("docx_no_text")
    return markdown


def _limit_memory() -> None:
    """Only this process may die of a file that needs too much memory."""
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY_BYTES, MAX_MEMORY_BYTES))


def _main(argv: list[str]) -> int:
    try:
        _limit_memory()
        _check_archive(argv[1])
        output = json.dumps(_read_pieces(argv[1]), ensure_ascii=False).encode("utf-8")
    except DocxTextError as exc:
        reason = exc.reason
    except Exception:  # noqa: BLE001 - Map any unexpected child error to a safe code.
        reason = "docx_structure_invalid"
    else:
        sys.stdout.buffer.write(output)
        return 0
    sys.stdout.buffer.write(reason.encode())
    return 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
