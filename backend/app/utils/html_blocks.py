"""A saved web page as Markdown: the text stored as documents.content.

The page is untrusted.  It is read by this file run as a child process
(``python -I html_blocks.py page.html``) with time, memory and size limits, so
only the standard library may be imported at the top.  Nothing is ever fetched:
links, images, scripts and style sheets are dropped, never followed.

Known limit: text hidden by a style sheet, not on the element, is kept.  A page
with text of its own inside a <form> is refused, not imported without it.
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from itertools import takewhile
from pathlib import Path
from typing import NamedTuple

HTML_EXTENSIONS = (".html", ".htm")
HTML_EXTRACT_TIMEOUT_SECONDS = 60
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_MEMORY_BYTES = 2 * 1024**3
MAX_DEPTH = 1000
# All three count the whole page; cells are counted with merged cells filled in.
MAX_CHARS = 10_000_000
MAX_OUTPUT_BYTES = 4 * MAX_CHARS  # a character takes four bytes at most
MAX_TABLE_CELLS = 20_000
MAX_TABLE_COLUMNS = 100
# A longer merged cell is written once; the other cells it covers refer to it.
MAX_REPEATED_CELL_CHARS = 200
SAME_AS_ABOVE = "（同上）"

HTML_LIMIT_REASONS = frozenset(
    {
        "html_file_budget_exceeded",
        "html_nesting_budget_exceeded",
        "html_table_budget_exceeded",
        "html_text_budget_exceeded",
        "html_timeout",
    }
)
_KNOWN_ERROR_CODES = HTML_LIMIT_REASONS | {
    "html_encoding_unsupported",
    "html_form_text",
    "html_structure_invalid",
}

_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_SECTIONS = frozenset({"thead", "tbody", "tfoot"})
_CELLS = frozenset({"td", "th", "caption"})
_TABLE_PARTS = _SECTIONS | _CELLS | {"tr"}
# Elements that start a new paragraph.
_BLOCKS = (
    _HEADINGS
    | _TABLE_PARTS
    | frozenset(
        {
            "address",
            "article",
            "aside",
            "blockquote",
            "body",
            "center",
            "dd",
            "details",
            "dialog",
            "div",
            "dl",
            "dt",
            "fieldset",
            "figcaption",
            "figure",
            "footer",
            "form",
            "header",
            "hr",
            "legend",
            "li",
            "main",
            "menu",
            "nav",
            "ol",
            "p",
            "pre",
            "section",
            "summary",
            "table",
            "ul",
        }
    )
)
_DROPPED = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "button",
        "svg",
        "iframe",
    }
)
# They have no end tag, so they must never wait on the stack for one.
_VOID = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
# A start tag that ends these open elements, looked for up to the nearest of those.
_IMPLIED_ENDS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "li": (frozenset({"li"}), frozenset({"ul", "ol", "menu", "table"}) | _CELLS),
    **dict.fromkeys(
        ("dt", "dd"),
        (frozenset({"dt", "dd"}), frozenset({"dl", "table"}) | _CELLS),
    ),
    **dict.fromkeys(("td", "th"), (_CELLS, frozenset({"table"}))),
    "tr": (_CELLS | {"tr"}, frozenset({"table"})),
    **dict.fromkeys(_SECTIONS | {"caption"}, (_TABLE_PARTS, frozenset({"table"}))),
}
# What a form asks for, not what the page says.
_FORM_CONTROLS = ("label", "legend", "select", "textarea", "datalist", "output")
_HIDDEN = "#hidden"
_FORM = "#form"
_ARTICLE_HEADER = "#article-header"

_META_CHARSET = re.compile(
    rb"<meta\b[^>]*?charset\s*=\s*[\"']?\s*([\w-]+)", re.IGNORECASE
)
_WHITESPACE = re.compile(r"\s+")
_WIDE = re.compile("[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
# Page text that Markdown would read as a heading, a quote or a code fence.
_MARKDOWN_MARK = re.compile(r"^(\s*)(?=#|>|`{3}|~{3})", re.MULTILINE)
_BACKTICKS = re.compile(r"`{3,}")


class HtmlTextError(ValueError):
    """HTML text extraction failed with a stable machine-readable reason code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Piece(NamedTuple):
    kind: str  # heading, paragraph, list, code or table
    text: str
    in_main: bool
    in_article: bool


@dataclass
class _Cell:
    is_header: bool
    colspan: int
    rowspan: int  # 0 means down to the end of the row group
    pieces: list[_Piece] = field(default_factory=list)


@dataclass
class _Row:
    in_head: bool
    group: int
    cells: list[_Cell] = field(default_factory=list)


@dataclass
class _Table:
    # Where the text around the table goes, and the open list items around it.
    outer: list[_Piece]
    outer_items: list[str | None]
    caption: list[_Piece] = field(default_factory=list)
    rows: list[_Row] = field(default_factory=list)
    row: _Row | None = None
    group: int = 0
    in_head: bool = False
    # Holds a heading or a table: it arranges the page, it is not data.
    is_layout: bool = False


def _space(match: re.Match[str]) -> str:
    """One space, but none for a line break in the source between Chinese characters."""
    text, start, end = match.string, match.start(), match.end()
    if (
        "\n" in match[0]
        and _WIDE.match(text[max(start - 1, 0) : start])
        and _WIDE.match(text[end : end + 1])
    ):
        return ""
    return " "


def _span(value: str | None) -> int:
    number = re.match(r"\s*(\d{1,9})", value or "")
    return int(number[1]) if number else 1


def _is_hidden(attrs: Sequence[tuple[str, str | None]]) -> bool:
    for name, value in attrs:
        value = "".join((value or "").split()).lower()
        if (
            name == "hidden"
            or (name == "aria-hidden" and value == "true")
            or (
                name == "style"
                and ("display:none" in value or "visibility:hidden" in value)
            )
        ):
            return True
    return False


class _PageReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.pieces: list[_Piece] = []
        self.title: list[str] = []
        self.articles = 0
        # Where text was dropped with a form: (in <main>, in <article>).
        self.form_text: set[tuple[bool, bool]] = set()
        self._out = self.pieces
        self._chars = 0
        self._table_cells = 0
        # Open elements, each with the reason its text is dropped, if any.
        self._stack: list[tuple[str, str]] = []
        self._open: Counter[str] = Counter()
        self._tables: list[_Table] = []
        self._heading = 0
        # The next number of each open list; None for bullets.
        self._lists: list[int | None] = []
        # What the next line of each open item starts with; None once a heading,
        # a table or code has ended the list.
        self._items: list[str | None] = []
        self._lines: list[list[str]] = [[]]

    @property
    def _skipping(self) -> bool:
        return (
            self._open[_HIDDEN] > 0
            or self._open[_FORM] > 0
            or (self._open[_ARTICLE_HEADER] > 0 and not self._open["h1"])
        )

    @property
    def _place(self) -> tuple[bool, bool]:
        return self._open["main"] > 0, self._open["article"] > 0

    def _spend(self, *, chars: int = 0, cells: int = 0) -> None:
        self._chars += chars
        self._table_cells += cells
        if self._chars > MAX_CHARS:
            raise HtmlTextError("html_text_budget_exceeded")
        if self._table_cells > MAX_TABLE_CELLS:
            raise HtmlTextError("html_table_budget_exceeded")

    def _emit(self, kind: str, text: str, *, spent: int = 0) -> None:
        self._spend(chars=len(text) - spent)
        self._out.append(_Piece(kind, text, *self._place))
        if kind in ("heading", "table", "code"):
            self._items = [None] * len(self._items)

    def _flush(self) -> None:
        """End the paragraph being read."""
        lines, self._lines = ["".join(parts) for parts in self._lines], [[]]
        if self._open["pre"]:
            code = "\n".join(line.rstrip() for line in lines).strip("\n")
            if code.strip():
                self._emit("code", code)
            return
        lines = [_WHITESPACE.sub(_space, line).strip() for line in lines]
        lines = [line for line in lines if line]
        if not lines:
            return
        if self._heading:
            # Only its first paragraph, or an unclosed heading would take the rest.
            level, self._heading = self._heading, 0
            if self._tables and self._out is not self._tables[-1].caption:
                self._tables[-1].is_layout = True
            self._emit("heading", f"{'#' * level} {' '.join(lines)}")
        elif self._items and (marker := self._items[-1]) is not None:
            indent = "  " * (len(self._items) - 1)
            blank = " " * len(marker)
            # Counted before it is built: deep items repeat much more than they say.
            spent = (len(indent) + len(marker)) * len(lines)
            self._spend(chars=spent)
            text = indent + marker + f"\n{indent}{blank}".join(lines)
            self._emit("list", text, spent=spent)
            self._items[-1] = blank
        else:
            self._emit("paragraph", "\n".join(lines))

    def handle_data(self, data: str) -> None:
        if self._open["title"] and not self._open[_HIDDEN]:
            self._spend(chars=len(data))
            self.title.append(data)
        elif not self._skipping:
            self._lines[-1].append(data)
        elif (
            self._open[_FORM]
            and not self._open[_HIDDEN]
            and not any(self._open[tag] for tag in _FORM_CONTROLS)
            and data.strip()
        ):
            self.form_text.add(self._place)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Outside drawings and formulas "<div hidden/>" stays open, as in a browser.
        if not (self._open["svg"] or self._open["math"]):
            self.handle_starttag(tag, attrs)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCKS:
            self._end_implied(frozenset({"p"}), _CELLS | {"table", "button"})
        if tag in _IMPLIED_ENDS:
            self._end_implied(*_IMPLIED_ENDS[tag])
        if tag in _BLOCKS and not self._skipping:
            self._flush()
        if tag in _VOID:
            if tag == "br" and not self._skipping:
                self._lines.append([])
            return
        if len(self._stack) >= MAX_DEPTH:
            raise HtmlTextError("html_nesting_budget_exceeded")
        dropped = ""
        if _is_hidden(attrs):
            dropped = _HIDDEN
        elif tag == "header" and self._open["article"]:
            dropped = _ARTICLE_HEADER  # its h1 is the title of the article
        elif tag in _DROPPED:
            dropped = _FORM if tag == "form" else _HIDDEN
        self._stack.append((tag, dropped))
        self._open[tag] += 1
        if dropped:
            self._open[dropped] += 1
        if not self._skipping:
            self._start(tag, dict(attrs))

    def _start(self, tag: str, attrs: dict[str, str | None]) -> None:
        if tag in _HEADINGS:
            self._heading = int(tag[1])
        elif tag == "article":
            self.articles += 1
        elif tag in ("ul", "ol"):
            self._lists.append(_span(attrs.get("start")) if tag == "ol" else None)
        elif tag == "li":
            number = self._lists[-1] if self._lists else None
            self._items.append("- " if number is None else f"{number}. ")
            if number is not None:
                self._lists[-1] = number + 1
        elif tag == "table":
            if self._tables:
                self._tables[-1].is_layout = True
            self._tables.append(_Table(self._out, self._items))
            self._items = []
        elif tag in _TABLE_PARTS and self._tables:
            self._start_table_part(tag, attrs)

    def _start_table_part(self, tag: str, attrs: dict[str, str | None]) -> None:
        table = self._tables[-1]
        if tag in _SECTIONS:
            table.group += 1
            table.in_head = tag == "thead"
            table.row = None
        elif tag == "caption":
            self._out = table.caption
        else:
            if tag == "tr" or table.row is None:
                table.row = _Row(table.in_head, table.group)
                table.rows.append(table.row)
            if tag != "tr":
                colspan = max(_span(attrs.get("colspan")), 1)
                cell = _Cell(tag == "th", colspan, _span(attrs.get("rowspan")))
                table.row.cells.append(cell)
                self._out = cell.pieces

    def handle_endtag(self, tag: str) -> None:
        # "<h2>…</h3>" ends the h2, as in a browser.
        names = _HEADINGS if tag in _HEADINGS else {tag}
        if not any(self._open[name] for name in names):
            return
        stops: Collection[str] = _BLOCKS
        if tag == "table":
            stops = ()
        elif tag in _TABLE_PARTS:
            stops = ("table",)
        elif tag in _BLOCKS or tag in _DROPPED:
            stops = _CELLS | {"table"}
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] in names:
                self._pop_to(index)
                return
            if self._stack[index][0] in stops:
                return

    def _end_implied(self, names: frozenset[str], stops: frozenset[str]) -> None:
        if not any(self._open[name] for name in names):
            return
        outermost = len(self._stack)
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] in stops:
                break
            if self._stack[index][0] in names:
                outermost = index
        self._pop_to(outermost)

    def _pop_to(self, length: int) -> None:
        while len(self._stack) > length:
            tag, dropped = self._stack[-1]
            if not self._skipping:
                if tag in _BLOCKS:
                    self._flush()
                self._end(tag)
            self._stack.pop()
            self._open[tag] -= 1
            if dropped:
                self._open[dropped] -= 1

    def _end(self, tag: str) -> None:
        if tag in _HEADINGS:
            self._heading = 0
        elif tag in ("ul", "ol"):
            self._lists.pop()
        elif tag == "li":
            self._items.pop()
        elif tag == "table":
            self._end_table()
        elif tag in _TABLE_PARTS and self._tables:
            table = self._tables[-1]
            if tag in _SECTIONS:
                table.group += 1
                table.in_head = False
            if tag in _CELLS:
                self._out = table.outer
            else:
                table.row = None

    def _end_table(self) -> None:
        table = self._tables.pop()
        self._out = table.outer
        self._items = table.outer_items
        self._out.extend(table.caption)
        if table.is_layout or all(len(row.cells) < 2 for row in table.rows):
            for row in table.rows:
                for cell in row.cells:
                    self._out.extend(cell.pieces)
            return
        rows = self._filled_rows(table.rows)
        if rows:
            lines = [f"| {' | '.join(row)} |" for row in _with_column_names(rows)]
            lines.insert(1, "|" + "---|" * len(rows[0][1]))
            self._emit("table", "\n".join(lines))

    def _filled_rows(self, rows: list[_Row]) -> list[tuple[_Row, list[str]]]:
        """Each row's text in every column, merged cells repeated in all they cover."""
        filled: list[tuple[_Row, dict[int, str]]] = []
        # Column -> rows still covered by a cell from above (-1: all), and its text.
        carried: dict[int, tuple[int, str]] = {}
        width = 0
        for index, row in enumerate(rows):
            if index and row.group != rows[index - 1].group:
                carried = {}
            line = {column: text for column, (_, text) in carried.items()}
            self._spend(cells=len(line), chars=sum(map(len, line.values())))
            carried = {
                column: (left - 1, text)
                for column, (left, text) in carried.items()
                if left != 1
            }
            column = 0
            for cell in row.cells:
                while column in line:
                    column += 1
                text = _cell_text(cell)
                repeated = (
                    text if len(text) <= MAX_REPEATED_CELL_CHARS else SAME_AS_ABOVE
                )
                # A column where no cell starts would only repeat the one before.
                width = max(width, column + 1)
                for covered in range(column, column + cell.colspan):
                    if covered >= MAX_TABLE_COLUMNS:
                        raise HtmlTextError("html_table_budget_exceeded")
                    line[covered] = text if covered == column else repeated
                    self._spend(cells=1, chars=len(line[covered]))
                    if cell.rowspan != 1:
                        carried[covered] = (cell.rowspan - 1, repeated)
                column += cell.colspan
            filled.append((row, line))
        return [
            (row, [line.get(column, "") for column in range(width)])
            for row, line in filled
            # A row of nothing, or of dashes only, would read as a Markdown rule.
            if any(text.strip("|:- ") for text in line.values())
        ]


def _cell_text(cell: _Cell) -> str:
    text = " ".join(piece.text.strip().removeprefix("- ") for piece in cell.pieces)
    return " ".join(text.split()).replace("|", "\\|")


def _with_column_names(rows: list[tuple[_Row, list[str]]]) -> list[list[str]]:
    """The rows with those naming the columns joined into one: "上级/下级"."""
    names = [row.in_head for row, _ in rows]
    if not any(names):
        names = [all(cell.is_header for cell in row.cells) for row, _ in rows]
    count = len(list(takewhile(bool, names)))
    texts = [line for _, line in rows]
    if count == len(rows):
        count = 1
    elif not count and any(cell.is_header for row, _ in rows for cell in row.cells):
        # Its th cells name the rows, so nothing names the columns.
        return [[""] * len(texts[0]), *texts]
    count = max(count, 1)
    header = [
        "/".join(dict.fromkeys(filter(None, column))) for column in zip(*texts[:count])
    ]
    return [header, *texts[count:]]


def _markdown(pieces: Sequence[_Piece]) -> str:
    parts: list[str] = []
    above = ""
    for kind, text, *_ in pieces:
        if kind == "code":
            fence = max(["``", *_BACKTICKS.findall(text)], key=len) + "`"
            text = f"{fence}\n{text}\n{fence}"
        elif kind in ("paragraph", "list"):
            text = _MARKDOWN_MARK.sub(r"\1\\", text)
        if parts:
            parts.append("\n" if above == kind == "list" else "\n\n")
        parts.append(text)
        above = kind
    return "".join(parts)


def html_to_markdown(page: str) -> str:
    """The Markdown of one page; "" when it has no text of its own."""
    reader = _PageReader()
    reader.feed(page.replace("\r\n", "\n").replace("\r", "\n"))
    reader.close()
    reader._pop_to(0)
    reader._flush()
    pieces = [piece for piece in reader.pieces if piece.in_main]
    lost = any(in_main for in_main, _ in reader.form_text)
    if not pieces and not lost:
        if reader.articles == 1:
            pieces = [piece for piece in reader.pieces if piece.in_article]
        lost = any(in_article or not pieces for _, in_article in reader.form_text)
    if lost:
        raise HtmlTextError("html_form_text")
    pieces = pieces or reader.pieces
    title = " ".join("".join(reader.title).split())
    if pieces and title and not any(piece.text.startswith("# ") for piece in pieces):
        pieces = [_Piece("heading", f"# {title}", False, False), *pieces]
    text = _markdown(pieces)
    if len(text) > MAX_CHARS:  # with the marks and blank lines Markdown adds
        raise HtmlTextError("html_text_budget_exceeded")
    return text


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        declared = _META_CHARSET.search(raw[:4096])
    if declared and declared[1].lower() in (b"gbk", b"gb2312", b"gb18030"):
        try:
            return raw.decode("gb18030")
        except UnicodeDecodeError:
            pass
    raise HtmlTextError("html_encoding_unsupported")


def extract_html_text(
    file_path: Path, *, timeout_seconds: float = HTML_EXTRACT_TIMEOUT_SECONDS
) -> str:
    """The page as Markdown, read in an isolated subprocess with a hard timeout."""
    from app.utils.child_process import (
        ChildOutputError,
        ChildTimeoutError,
        run_isolated,
    )
    from app.utils.document_chunk import _BINARY_CONTROL_RE

    try:
        exit_code, output = run_isolated(
            Path(__file__),
            file_path,
            timeout_seconds=timeout_seconds,
            max_output_bytes=MAX_OUTPUT_BYTES,
        )
    except ChildTimeoutError as exc:
        raise HtmlTextError("html_timeout") from exc
    except ChildOutputError as exc:
        raise HtmlTextError("html_text_budget_exceeded") from exc
    if exit_code != 0:
        reason = output[:100].decode("ascii", errors="replace")
        known = reason in _KNOWN_ERROR_CODES
        raise HtmlTextError(reason if known else "html_structure_invalid")
    text = output.decode("utf-8")
    if _BINARY_CONTROL_RE.search(text):
        raise HtmlTextError("html_binary_control_chars")
    if not text.strip():
        raise HtmlTextError("html_no_text")
    return text


def _limit_memory() -> None:
    """Only this process may die of a page that needs too much memory."""
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY_BYTES, MAX_MEMORY_BYTES))


def _main(argv: list[str]) -> int:
    try:
        _limit_memory()
        with open(argv[1], "rb") as source:
            raw = source.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise HtmlTextError("html_file_budget_exceeded")
        output = html_to_markdown(_decode(raw)).encode("utf-8")
    except HtmlTextError as exc:
        reason = exc.reason
    except Exception:  # noqa: BLE001 - Map any unexpected child error to a safe code.
        reason = "html_structure_invalid"
    else:
        sys.stdout.buffer.write(output)
        return 0
    sys.stdout.buffer.write(reason.encode())
    return 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
