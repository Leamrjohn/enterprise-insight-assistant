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
from statistics import median
from typing import Any

MAX_PAGES = 500
MAX_CHARS = 10_000_000
# Lines plus table cells: each costs memory even when it holds no text.
MAX_ITEMS = 200_000
MAX_MEMORY_BYTES = 2 * 1024**3
# A double border leaves an empty column this narrow (in points) between its lines.
_MAX_BORDER_WIDTH = 6
# Images over this much of a page may be a scan of it; some scanners cut it in strips.
_SCAN_SHARE = 0.5
# A wider gap inside a line, in font sizes, stands between two columns.
_COLUMN_GAP = 1.5
# Text set in two columns, all in font sizes.  Shorter pieces side by side are a table.
# shortcut: columns less than one size apart, on the same baselines, still read as one
# line; find the gutter from the whole page's empty strips if real documents have them.
# shortcut: a table of equally long cells closer than _MAX_GUTTER reads as two columns;
# compare where rows start on both sides if real documents have such tables.
_GUTTER = 1.0
_MAX_GUTTER = 4
_PROSE_WIDTH = 10
_RAGGED = 2
_MIN_PAIRS = 3
# Prose breaks its lines at the column's edge; cells of a table end anywhere.
_FULL_LINES_SHARE = 0.6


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


def _pieces(line: dict[str, Any]) -> list[dict[str, float]]:
    """The line cut at its wide gaps, without the pieces too short to be prose."""
    chars = sorted(line["chars"], key=lambda char: char["x0"])
    size = _line(line)["size"]
    pieces: list[dict[str, float]] = []
    for char in chars:
        if not pieces or char["x0"] - pieces[-1]["x1"] > _GUTTER * size:
            pieces.append({key: char[key] for key in ("x0", "x1", "top", "bottom")})
            pieces[-1]["size"] = size
            continue
        for key, widest in (("x1", max), ("top", min), ("bottom", max)):
            pieces[-1][key] = widest(pieces[-1][key], char[key])
    return [p for p in pieces if p["x1"] - p["x0"] >= _PROSE_WIDTH * size]


def _read_lines(
    rest: Any, boxes: list[tuple[float, float, float, float]]
) -> tuple[list[dict[str, Any]], bool]:
    """The page's lines in reading order, and whether that order is in doubt.

    Two columns are read one after the other, between the lines and tables that run
    across both.  Each step passes over the page once, however it is laid out.
    """
    lines = rest.extract_text_lines()
    across = [_line(line) for line in lines]
    pairs = [
        (left, right)
        for pair in pairwise(piece for line in lines for piece in _pieces(line))
        for left, right in [sorted(pair, key=lambda piece: piece["x0"])]
        if left["x1"] < right["x0"]
        and min(left["bottom"], right["bottom"]) > max(left["top"], right["top"])
    ]
    if len(pairs) < _MIN_PAIRS:
        return across, False
    low = max(left["x1"] for left, _ in pairs)
    high = min(right["x0"] for _, right in pairs)
    size = median(left["size"] for left, _ in pairs)
    # Three columns, a gutter that moves, or cells of a table far apart.
    if not _GUTTER / 2 * size <= high - low <= _MAX_GUTTER * size:
        return across, True
    middle, margin = (low + high) / 2, (high - low) / 4

    def crosses(x0: float, x1: float) -> bool:
        return x0 < middle + margin and x1 > middle - margin

    if not all(crosses(box[0], box[2]) for box in boxes):
        return across, True
    crossing = [
        any(crosses(char["x0"], char["x1"]) for char in line["chars"]) for line in lines
    ]
    breaks = sorted(
        [line["top"] for line, is_crossing in zip(lines, crossing) if is_crossing]
        + [box[1] for box in boxes]
    )

    def band(item: dict[str, Any]) -> int:
        return bisect_right(breaks, item["top"])

    # The columns' outer edges, by side.
    edges = (
        (min(left["x0"] for left, _ in pairs), low),
        (high, max(right["x1"] for _, right in pairs)),
    )
    paired = Counter(band(left) for left, _ in pairs)
    for side, (_, edge) in enumerate(edges):
        full = Counter(
            band(pair[0])
            for pair in pairs
            if pair[side]["x1"] >= edge - _RAGGED * pair[side]["size"]
        )
        if any(full[n] < _FULL_LINES_SHARE * count for n, count in paired.items()):
            return across, True

    ordered = []
    whole = set()
    for line, is_crossing, read in zip(lines, crossing, across):
        if is_crossing or band(line) not in paired:
            ordered.append((band(line), 0, read))
            whole.update(id(char) for char in line["chars"])

    def column(side: int) -> list[dict[str, Any]]:
        return rest.filter(
            lambda char: (
                id(char) not in whole
                and ((char["x0"] + char["x1"]) / 2 > middle) == bool(side)
            )
        ).extract_text_lines()

    for side, (left, right) in enumerate(edges):
        ordered += [
            (band(line), side + 1, {**_line(line), "left": left, "right": right})
            for line in column(side)
        ]
    ordered.sort(key=lambda entry: (entry[0], entry[1], entry[2]["top"]))
    return [line for _, _, line in ordered], False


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


def _is_picture(page: Any) -> bool:
    left, top, right, bottom = page.bbox
    covered = sum(
        max(min(image["x1"], right) - max(image["x0"], left), 0)
        * max(min(image["bottom"], bottom) - max(image["top"], top), 0)
        for image in page.images
    )
    return covered >= _SCAN_SHARE * page.width * page.height


def _page(page: Any, budget: _Budget) -> dict[str, Any]:
    tables: list[dict[str, Any]] = []
    holders: list[Callable[[float, float], bool]] = []
    boxes = []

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
            boxes.append(table.bbox)
    rest = page.filter(
        lambda item: (
            item["object_type"] == "char"
            and not is_read((item["x0"], item["top"], item["x1"], item["bottom"]))
        )
    )
    lines, columns_unclear = _read_lines(rest, boxes)
    for line in lines:
        budget.spend(chars=len(line["text"]), items=1)
    return {
        "width": float(page.width),
        "height": float(page.height),
        "lines": lines,
        "tables": tables,
        "columns_unclear": columns_unclear,
        "is_picture": _is_picture(page),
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
