"""Child process of pdf_blocks: what stands where on each page of a PDF, as JSON.

Runs as ``python -I pdf_layout.py file.pdf``, so it may import only the standard
library and pdfplumber.  It decides nothing about headings or paragraphs.
"""

from __future__ import annotations

import json
import logging
import sys
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable
from itertools import pairwise
from typing import Any

MAX_PAGES = 500
MAX_CHARS = 10_000_000
# Lines plus table cells: each costs memory even when it holds no text.
MAX_ITEMS = 200_000
MAX_MEMORY_BYTES = 2 * 1024**3
# A double border leaves an empty column this narrow (in points) between its lines.
_MAX_BORDER_WIDTH = 6
# A wider gap inside a line, in font sizes, stands between two columns.
# shortcut: text set in two columns is read straight across, which pypdf does not do;
# split such pages before R9 turns this parser on if real documents have them.
_COLUMN_GAP = 1.5


class LayoutError(Exception):
    """Carries one of the reason codes pdf_text knows."""


def _limit_memory() -> None:
    """A PDF can unpack to any size; only this process may die of it."""
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY_BYTES, MAX_MEMORY_BYTES))


class _Budget:
    def __init__(self) -> None:
        self.chars = MAX_CHARS
        self.items = MAX_ITEMS

    def spend(self, *, chars: int = 0, items: int = 0) -> None:
        self.chars -= chars
        self.items -= items
        if self.chars < 0 or self.items < 0:
            raise LayoutError("pdf_text_budget_exceeded")


def _line(line: dict[str, Any]) -> dict[str, Any]:
    chars = sorted(line["chars"], key=lambda char: char["x0"])
    size = Counter(round(char["size"] * 2) / 2 for char in chars).most_common(1)[0][0]
    return {
        **{key: line[key] for key in ("text", "x0", "x1", "top", "bottom")},
        "size": size,
        "columns": any(
            right["x0"] - left["x1"] > _COLUMN_GAP * size
            for left, right in pairwise(chars)
        ),
    }


def _table(
    table: Any, budget: _Budget
) -> tuple[dict[str, Any], Callable[[float, float], bool]] | None:
    """The table's full grid, and whether a point is inside one of its cells.

    A merged cell repeats its text in all it covers.  The outline of a table can
    hold text that no cell does, e.g. beside rows with only their first cell ruled.
    """
    texts = {
        cell: text or ""
        for row, row_texts in zip(table.rows, table.extract())
        for cell, text in zip(row.cells, row_texts)
        if cell is not None
    }
    xs = sorted({x for cell in texts for x in (cell[0], cell[2])})
    ys = sorted({y for cell in texts for y in (cell[1], cell[3])})
    # Checked before the grid is built: a few cells can span a huge one.
    budget.spend(items=(len(xs) - 1) * (len(ys) - 1))
    column_of = {x: index for index, x in enumerate(xs)}
    row_of = {y: index for index, y in enumerate(ys)}
    grid: list[list[str | None]] = [[None] * (len(xs) - 1) for _ in ys[1:]]
    for (x0, top, x1, bottom), text in texts.items():
        for row in range(row_of[top], row_of[bottom]):
            for column in range(column_of[x0], column_of[x1]):
                budget.spend(chars=len(text))
                grid[row][column] = text
    rows = [
        row
        for row in ([cell or "" for cell in cells] for cells in grid)
        if any(cell.strip() for cell in row)
    ]
    kept = [
        column
        for column, (left, right) in enumerate(pairwise(xs))
        if right - left > _MAX_BORDER_WIDTH or any(row[column].strip() for row in rows)
    ]
    # One column is a box drawn around text, not a table.
    if not rows or len(kept) < 2:
        return None

    def holds(x: float, y: float) -> bool:
        if not (xs[0] <= x < xs[-1] and ys[0] <= y < ys[-1]):
            return False
        return grid[bisect_right(ys, y) - 1][bisect_right(xs, x) - 1] is not None

    return {
        "top": ys[0],
        "lefts": [xs[column] for column in kept],
        "rows": [[row[column] for column in kept] for row in rows],
    }, holds


def _page(page: Any, budget: _Budget) -> dict[str, Any]:
    tables: list[dict[str, Any]] = []
    holders: list[Callable[[float, float], bool]] = []

    def is_read(box: tuple[float, float, float, float]) -> bool:
        x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        return any(holds(x, y) for holds in holders)

    found = page.find_tables() if page.chars else []
    # Largest first: a table inside a cell is part of that cell's text.
    for table in sorted(
        found,
        key=lambda t: (t.bbox[0] - t.bbox[2]) * (t.bbox[3] - t.bbox[1]),
    ):
        if is_read(table.bbox):
            continue
        parsed = _table(table, budget)
        if parsed:
            tables.append(parsed[0])
            holders.append(parsed[1])
    rest = page.filter(
        lambda item: (
            item["object_type"] == "char"
            and not is_read((item["x0"], item["top"], item["x1"], item["bottom"]))
        )
    )
    lines = []
    for line in rest.extract_text_lines():
        budget.spend(chars=len(line["text"]), items=1)
        lines.append(_line(line))
    return {
        "width": float(page.width),
        "height": float(page.height),
        "lines": lines,
        "tables": tables,
    }


def extract_layout(path: str) -> dict[str, Any]:
    try:
        import pdfplumber
    except ImportError as exc:
        raise LayoutError("parser_dependency_unavailable") from exc

    budget = _Budget()
    pages = []
    with pdfplumber.open(path) as pdf:
        if pdf.doc.encryption is not None:
            raise LayoutError("pdf_encrypted")
        if len(pdf.pages) > MAX_PAGES:
            raise LayoutError("pdf_page_budget_exceeded")
        for page in pdf.pages:
            pages.append(_page(page, budget))
            page.close()  # drops the page's parsed objects, not the file
    return {"version": pdfplumber.__version__, "pages": pages}


def main(argv: list[str]) -> int:
    try:
        _limit_memory()
        layout = json.dumps(extract_layout(argv[1]), ensure_ascii=False)
        output = layout.encode("utf-8")
    except LayoutError as exc:
        reason = str(exc)
    except Exception:  # noqa: BLE001 - Map any unexpected child error to a safe code.
        reason = "pdf_structure_invalid"
    else:
        sys.stdout.buffer.write(output)
        return 0
    sys.stderr.flush()
    sys.stderr.buffer.write(f"\n{reason}\n".encode())
    return 1


if __name__ == "__main__":
    # The parent keeps all this process prints, and only the last line has a use.
    logging.disable()
    raise SystemExit(main(sys.argv))
