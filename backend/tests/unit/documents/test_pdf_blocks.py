"""RAG R6: PDFs read as headings, paragraphs and tables, with a safe way back."""

import json
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest
from app.core.settings import get_settings
from app.modules.documents import ingestion
from app.modules.documents.ingestion import (
    build_chunks,
    check_passages,
    process_document_chunks,
    read_document_file,
    read_document_groups,
)
from app.modules.documents.schemas import DocumentOut
from app.utils import document_chunk, pdf_blocks, pdf_layout
from app.utils.document_blocks import Block, render_blocks
from app.utils.document_chunk import (
    PASSAGE_CHUNK_STRATEGY,
    PASSAGE_V2_CHUNK_STRATEGY,
    SECTION_CHUNK_STRATEGY,
)
from app.utils.pdf_blocks import _join, _Line, _Page, _Table, layout_blocks, parse_pdf
from app.utils.pdf_text import PdfTextError, extract_pdf_pages
from pypdf import PdfWriter
from pypdf.generic import NameObject, StreamObject
from tests.unit.documents.test_document_ingestion_service import (
    _create_pending_document,
    _write_pages,
)
from tests.unit.input_artifacts.test_parser import _write_text_pdf

FORMATS = Path(__file__).parents[2] / "fixtures" / "evaluation_rag_formats"
NAMES = {
    "P1": "P1_policy_hierarchy",
    "P2": "P2_bordered_tables",
    "P3": "P3_borderless_twocol",
    "P4": "P4_mixed_scanned",
}


def _sample(sample: str) -> Path:
    return FORMATS / "samples" / f"{NAMES[sample]}.pdf"


def _expected(sample: str) -> dict:
    path = FORMATS / "expected" / f"{NAMES[sample]}.expected.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def parsed() -> dict[str, tuple[list[Block], dict]]:
    return {sample: parse_pdf(_sample(sample)) for sample in NAMES}


def _heading_paths(blocks: list[Block]) -> list[list[str]]:
    paths: list[list[str]] = []
    open_headings: list[Block] = []
    for block in blocks:
        if block.kind == "heading":
            while open_headings and open_headings[-1].level >= block.level:
                open_headings.pop()
            open_headings.append(block)
            paths.append([heading.text for heading in open_headings])
    return paths


# --- the samples against their hand-checked answers


@pytest.mark.parametrize("sample", ["P1", "P2", "P4"])
def test_samples_have_the_expected_headings_text_and_empty_pages(
    parsed, sample: str
) -> None:
    blocks, report = parsed[sample]
    expected = _expected(sample)
    content = "".join(render_blocks(blocks).split())

    assert _heading_paths(blocks) == expected["heading_paths"]
    assert report["pages"] == expected["pages"]
    assert report["empty_pages"] == expected["empty_pages"]
    assert report["tables"] == len(expected["tables"])
    for snippet in expected.get("required_text_snippets", []):
        assert "".join(snippet.split()) in content
    for snippet in expected.get("forbidden_text_snippets", []):
        assert "".join(snippet.split()) not in content


@pytest.mark.parametrize("sample", ["P1", "P2", "P3", "P4"])
def test_no_line_the_older_reader_finds_is_lost(parsed, sample: str) -> None:
    pages = [
        ["".join(line.split()) for line in page.split("\n") if line.strip()]
        for page in extract_pdf_pages(_sample(sample))
    ]
    running = Counter(re.sub(r"\d+", "#", line) for page in pages for line in set(page))
    content = "".join(render_blocks(parsed[sample][0]).replace("|", "").split())
    lines = [
        line
        for page in pages
        for line in page
        if running[re.sub(r"\d+", "#", line)] < 3 or line.startswith("XC-EQ-0")
    ]

    assert len(lines) > 10
    assert [line for line in lines if line not in content] == []


def test_every_labelled_table_cell_is_right_and_on_its_page(parsed) -> None:
    tables = [block for block in parsed["P2"][0] if block.kind == "table"]
    for table, expected in zip(tables, _expected("P2")["tables"], strict=True):
        columns = list(table.rows[0])
        assert columns == expected["columns"]
        assert len(table.rows) - 1 == expected.get("row_count", 6)
        assert len(table.row_pages) == len(table.rows)
        for cell in expected["cells"]:
            key = cell["row_key"].split("|")
            (index,) = [
                i for i, row in enumerate(table.rows) if list(row[: len(key)]) == key
            ]
            assert table.rows[index][columns.index(cell["column"])] == cell["value"]
            assert table.row_pages[index] == cell["page"]


def test_table_over_three_pages_keeps_column_names_and_pages_in_every_chunk(
    parsed,
) -> None:
    source = read_document_file(_sample("P2"), document_name="", as_blocks=True)
    content, by_strategy = build_chunks(
        source.groups,
        document_name="台账",
        file_type=".pdf",
        count=len,
        blocks=source.blocks,
    )

    assert content == render_blocks(parsed["P2"][0])
    ledger = next(b for b in reversed(parsed["P2"][0]) if b.kind == "table")
    page_of = dict(zip((row[0] for row in ledger.rows), ledger.row_pages))
    seen: set[str] = set()
    for chunk in by_strategy[PASSAGE_V2_CHUNK_STRATEGY]:
        ids = [row_id for row_id in page_of if f"{row_id} " in chunk.content]
        ids = [row_id for row_id in ids if row_id != "设备编号"]
        ids += [i for i in page_of if f"设备编号：{i}；" in chunk.content]
        if ids:
            assert "设备编号" in chunk.content
            assert {page_of[row_id] for row_id in ids} == {chunk.page_number}
            seen.update(ids)
    assert len(seen) == 60
    parents = by_strategy[SECTION_CHUNK_STRATEGY]
    assert max(p.page_end or 0 for p in parents) == 4
    # The older chunks cannot tell which row is on which page, so they say nothing.
    assert {
        chunk.page_number
        for chunk in by_strategy[PASSAGE_CHUNK_STRATEGY]
        if "XC-EQ-0" in chunk.content
    } == {None}


def test_unruled_table_keeps_one_row_a_line_and_claims_no_table(parsed) -> None:
    blocks, report = parsed["P3"]

    assert report["tables"] == 0
    texts = [block.text for block in blocks if block.page == 1]
    assert "CH-E01 华东金牌总代 1200 4.5% 按季结算" in texts
    assert "CH-X02 高校联合实验室 150 1.5% 按年结算" in texts


def test_a_page_in_two_columns_is_read_one_column_after_the_other(parsed) -> None:
    blocks, report = parsed["P3"]
    expected = _expected("P3")
    content = "".join(render_blocks(blocks).split())

    assert _heading_paths(blocks) == expected["heading_paths"]
    for snippet in expected["required_text_snippets"]:
        assert "".join(snippet.split()) in content
    assert (report["parser"], report["warnings"]) == ("pdfplumber", [])


# --- the layout rules


def _line(text: str, top: float, *, x0=50.0, x1=None, size=10.0, columns=False):
    if x1 is None:
        x1 = x0 + size * len(text)
    return _Line(text, x0, x1, top, top + size, size, columns)


def _page(*lines: _Line, tables=()) -> _Page:
    return _Page(600, 800, list(lines), list(tables))


def _table(rows, *, top=100.0, lefts=(50.0, 150.0, 250.0)) -> _Table:
    return _Table(top, list(lefts), [tuple(row) for row in rows])


HEADER = ("编号", "名称", "金额")
FIRST = [HEADER, ("A-001", "电机", "12.5"), ("A-002", "阀门", "8")]


def _tables(*pages: _Page) -> list[Block]:
    return [block for block in layout_blocks(pages) if block.kind == "table"]


def test_a_table_goes_on_over_the_page_with_or_without_its_header() -> None:
    repeated = _tables(
        _page(tables=[_table(FIRST)]),
        _page(tables=[_table([HEADER, ("A-003", "泵", "3")])]),
        _page(tables=[_table([("A-004", "", "4")], lefts=(51.0, 152.0, 250.0))]),
    )

    (table,) = repeated
    assert [row[0] for row in table.rows] == [
        "编号",
        "A-001",
        "A-002",
        "A-003",
        "A-004",
    ]
    assert table.row_pages == (1, 1, 1, 2, 3)
    assert table.text.count("编号") == 1


@pytest.mark.parametrize(
    "second",
    [
        pytest.param(
            _page(tables=[_table([("客户", "地区", "负责人"), ("甲", "华东", "李")])]),
            id="other column names",
        ),
        pytest.param(
            _page(tables=[_table([("产品", "2024", "2025"), ("甲", "1", "2")])]),
            id="years as column names",
        ),
        pytest.param(
            _page(_line("表二", 80), tables=[_table([("A-003", "泵", "3")])]),
            id="a caption above",
        ),
        pytest.param(
            _page(tables=[_table([HEADER], lefts=(50.0, 160.0, 250.0))]),
            id="other column positions",
        ),
        pytest.param(
            _page(tables=[_table([HEADER[:2]], lefts=(50.0, 150.0))]),
            id="other column count",
        ),
    ],
)
def test_another_table_at_the_top_of_the_next_page_stays_apart(second) -> None:
    assert len(_tables(_page(tables=[_table(FIRST)]), second)) == 2


def test_tables_with_text_or_a_page_between_them_stay_apart() -> None:
    more = _page(tables=[_table([HEADER, ("A-003", "泵", "3")])])

    note = _line("以上为第一部分。", 300)
    assert len(_tables(_page(note, tables=[_table(FIRST)]), more)) == 2
    assert len(_tables(_page(tables=[_table(FIRST)]), _page(), more)) == 2


def test_a_title_inside_the_table_becomes_its_caption() -> None:
    blocks = layout_blocks([_page(tables=[_table([("二〇二六年预算",) * 3, *FIRST])])])

    assert [(b.kind, b.paragraph) for b in blocks] == [("paragraph", 1), ("table", 2)]
    assert blocks[0].text == "二〇二六年预算"
    assert blocks[1].rows[0] == HEADER


FULL = "公司各项费用坚持事前预算事中审批事后核销的原则所有支出均须先提交费用申请单并经负责人确认"


def test_wrapped_lines_join_but_paragraphs_items_and_pages_do_not() -> None:
    blocks = layout_blocks(
        [
            _page(
                _line(FULL, 100),
                _line("后方可入账。", 115),
                _line(FULL, 145),  # a wider space above, no indent
                _line("（1）" + FULL[3:], 160),
                _line("附明细", 175, x0=80),
                _line(FULL, 190),
            ),
            _page(_line("续在下一页。", 100)),
        ]
    )

    assert [(b.kind, b.text, b.page) for b in blocks] == [
        ("paragraph", FULL + "后方可入账。", 1),
        ("paragraph", FULL, 1),
        ("list", "（1）" + FULL[3:] + "附明细", 1),
        ("paragraph", FULL, 1),
        ("paragraph", "续在下一页。", 2),
    ]


def test_first_line_indent_opens_a_paragraph_and_a_decimal_does_not() -> None:
    blocks = layout_blocks(
        [
            _page(
                _line(FULL[:-2], 100, x0=70),
                _line(FULL[:-3] + "加班按", 115),
                _line("1.5 倍计算加班费", 130),
                _line(FULL, 145),
                _line(FULL[:-2], 160, x0=70),
            )
        ]
    )

    assert [b.kind for b in blocks] == ["paragraph"] * 3
    assert blocks[0].text == FULL[:-2] + FULL[:-3] + "加班按1.5 倍计算加班费"


def test_joining_lines_adds_a_space_only_between_words() -> None:
    assert _join("费用", "申请") == "费用申请"
    assert _join("gross", "margin") == "gross margin"
    assert _join("预算", "SLA") == "预算SLA"
    assert _join("CUST-", "0153") == "CUST-0153"
    assert _join("2025 -", "plan") == "2025 - plan"


def test_running_lines_go_only_when_they_repeat_in_the_margin() -> None:
    def page(number: int) -> _Page:
        return _page(
            _line("内部资料", 20),
            _line(f"正文{'一二三四'[number]}，见附件。", 100),
            _line("本页内容重复。", 120),
            _line(f"第 {number} 页", 780),
        )

    many = render_blocks(layout_blocks([page(n) for n in range(4)]))
    assert "内部资料" not in many and "页" not in many.replace("本页", "")
    assert many.count("本页内容重复。") == 4
    # Two pages are too few to tell a footer from text.
    assert "内部资料" in render_blocks(layout_blocks([page(0), page(1)]))


def test_rows_of_a_list_that_reach_into_the_margins_stay() -> None:
    rows = [f"EQ-{n:03d} 2026-01-{n % 28 + 1:02d} {n / 2}" for n in range(192)]
    pages = [
        _page(
            *(_line(row, 40 + 15 * n) for n, row in enumerate(rows[start : start + 48]))
        )
        for start in range(0, 192, 48)
    ]

    assert [block.text for block in layout_blocks(pages)] == rows


def test_a_header_that_repeats_the_title_in_small_print_goes() -> None:
    pages = [
        _page(_line("费用管理制度", 20), _line(f"正文第{n}句，见附件。", 200))
        for n in "一二三四"
    ]
    pages[0].lines.insert(1, _line("费用管理制度", 90, size=20))

    texts = [block.text for block in layout_blocks(pages)]

    assert texts.count("费用管理制度") == 1


def test_headings_by_size_and_number_without_contents_lines_or_figures() -> None:
    body = [_line("这是正文的一句话，说明制度的内容。", 300 + 40 * n) for n in range(4)]
    blocks = layout_blocks(
        [
            _page(
                _line("费用管理制度", 30, size=20),
                _line("第一章 总则........3", 80),
                _line("第一章 总则", 120, size=14),
                _line("一、适用范围", 160),
                _line("（一）总部", 200),
                _line("1,234.5", 240, size=30),
                *body,
            )
        ]
    )

    assert [(b.level, b.text) for b in blocks if b.kind == "heading"] == [
        (1, "费用管理制度"),
        (2, "第一章 总则"),
        (3, "一、适用范围"),
        (3, "（一）总部"),
    ]


def test_chapters_without_a_title_leave_level_one_to_the_document_name() -> None:
    lines = [
        _line(text, 100 + 40 * n, size=size)
        for n, (text, size) in enumerate(
            [("总则", 16), ("正文内容一二三四五。", 10), ("附则", 16), ("正文。", 10)]
        )
    ]
    blocks = layout_blocks([_page(*lines)])

    assert [b.level for b in blocks if b.kind == "heading"] == [2, 2]


def _draw(path: Path, content: bytes) -> None:
    """A one-page PDF with this drawing."""
    one_page = path.with_suffix(".page")
    _write_text_pdf(one_page, "x")
    writer = PdfWriter(clone_from=one_page)
    stream = StreamObject()
    stream.set_data(content)
    writer.pages[0][NameObject("/Contents")] = writer._add_object(stream.flate_encode())
    writer.write(path)


def test_text_beside_the_cells_of_a_half_ruled_table_is_kept(tmp_path) -> None:
    def text(x: int, y: int, value: str) -> str:
        return f"BT /F1 10 Tf {x} {y} Td ({value}) Tj ET\n"

    # Three ruled column names, then rows with only their first cell ruled.
    drawing = "".join(f"{50 + 100 * n} 700 100 20 re S\n" for n in range(3))
    drawing += "".join(
        text(55 + 100 * n, 706, name)
        for n, name in enumerate(("id", "owner", "amount"))
    )
    for row in (1, 2):
        y = 700 - 20 * row
        drawing += f"50 {y} 100 20 re S\n"
        for n, name in enumerate(("row", "owner", "amount")):
            drawing += text(55 + 100 * n, y + 6, f"{name}{row}")
    path = tmp_path / "half-ruled.pdf"
    _draw(path, drawing.encode())

    blocks, report = parse_pdf(path)

    assert report["tables"] == 1
    words = re.findall(r"\w+", render_blocks(blocks))
    assert sorted(words) == sorted(
        ["id", "owner", "amount"]
        + [f"{name}{row}" for row in (1, 2) for name in ("row", "owner", "amount")]
    )


def _text(x: float, y: float, value: str) -> str:
    return f"BT /F1 10 Tf {x} {y} Td ({value}) Tj ET\n"


def _full(word: str) -> str:
    """A line as wide as a column of 240 points."""
    return f"{word} ".ljust(43, "0")


def _columns(*columns: tuple[float, str], top: int, rows: int = 4) -> str:
    return "".join(
        _text(x, top - 14 * row, _full(f"{name}{row}"))
        for x, name in columns
        for row in range(rows)
    )


@pytest.mark.parametrize("offset", [0, 6])
@pytest.mark.parametrize("ruled", [False, True])
def test_text_or_a_table_across_the_page_parts_the_columns(
    tmp_path, offset: int, ruled: bool
) -> None:
    drawing = ""
    for top, left, right in ((700, "a", "b"), (500, "c", "d")):
        # Right first: the order in the file is not the order on the page.
        drawing += _columns((320, right), top=top - offset)
        drawing += _columns((50, left), top=top)
    if ruled:
        drawing += "50 560 250 20 re S\n300 560 260 20 re S\n"
        drawing += _text(55, 566, "across") + _text(305, 566, "amount")
    else:
        drawing += _text(50, 566, "across " + "0" * 84)
    path = tmp_path / "bands.pdf"
    _draw(path, drawing.encode())

    blocks, report = parse_pdf(path)

    def rows(name: str) -> list[str]:
        return [f"{name}{row}" for row in range(4)]

    found = re.findall(r"\b(?:[abcd]\d|across)\b", render_blocks(blocks))
    assert found == [*rows("a"), *rows("b"), "across", *rows("c"), *rows("d")]
    assert (report["tables"], report["warnings"]) == (int(ruled), [])


THREE_COLUMNS = "".join(
    _text(x, 700 - 14 * row, f"{name}{row} ".ljust(27, "0"))
    for x, name in ((50, "a"), (225, "b"), (400, "c"))
    for row in range(4)
)
# Cells as long as prose, but each row ends where it likes.
LONG_CELLS = "".join(
    _text(50, 700 - 14 * row, f"a{row} ".ljust(24 + 6 * row, "0"))
    + _text(320, 700 - 14 * row, f"b{row} ".ljust(42 - 6 * row, "0"))
    for row in range(4)
)
# Cells of one length end in line, as prose does.
EQUAL_CELLS = "".join(
    _text(50, 700 - 14 * row, f"a{row} ".ljust(24, "0"))
    + _text(320, 700 - 14 * row, f"b{row} ".ljust(24, "0"))
    for row in range(4)
)
PARTIES = "".join(
    _text(50, 700 - 14 * row, f"a{row} {left}") + _text(320, 700 - 14 * row, right)
    for row, (left, right) in enumerate(
        [
            ("Party A Xingchen Technology", "b0 Party B Shanghai Trading Co"),
            ("Address 1 Jiangnan Avenue", "b1 Address 2 Century Avenue"),
            ("Telephone 0571 1234 5678", "b2 Telephone 021 1234 5678"),
        ]
    )
)
TABLE_IN_A_COLUMN = (
    _columns((50, "a"), (320, "b"), top=700)
    + "50 600 100 20 re S\n150 600 100 20 re S\n"
    + _text(55, 606, "c0")
    + _text(155, 606, "c1")
)


def _document(tmp_path: Path, *drawings: str) -> Path:
    writer = PdfWriter()
    for number, drawing in enumerate(drawings):
        _draw(tmp_path / f"{number}.pdf", drawing.encode())
        writer.append(tmp_path / f"{number}.pdf")
    writer.write(tmp_path / "all.pdf")
    return tmp_path / "all.pdf"


@pytest.mark.parametrize(
    "drawing",
    [THREE_COLUMNS, LONG_CELLS, EQUAL_CELLS, PARTIES, TABLE_IN_A_COLUMN],
)
def test_only_a_page_with_unclear_columns_is_read_as_before(
    monkeypatch, tmp_path, drawing: str
) -> None:
    path = _document(tmp_path, _text(50, 700, "Quarterly revenue"), drawing)

    source = read_document_file(path, document_name="", as_blocks=True)

    assert source.blocks and source.parse_report
    assert [block.text for block in source.blocks if block.page == 1] == [
        "Quarterly revenue"
    ]
    second = [block.text for block in source.blocks if block.page == 2]
    assert "\n\n".join(second) == extract_pdf_pages(path)[1].strip()
    assert source.parse_report.parser == "pdfplumber"
    assert source.parse_report.warnings == ["pdf_columns_unclear:2"]

    # What only the layout reader finds is kept, in whatever order.
    monkeypatch.setattr(pdf_blocks, "extract_pdf_pages", lambda *_a, **_k: ["", ""])
    kept = render_blocks(parse_pdf(path)[0])
    words = set(re.findall(r"\b[abc]\d\b", drawing))
    assert words and words <= set(re.findall(r"\b[abc]\d\b", kept))


@pytest.mark.parametrize("drawing", [EQUAL_CELLS, PARTIES])
def test_cells_of_one_row_stay_together(tmp_path, drawing: str) -> None:
    content = render_blocks(parse_pdf(_document(tmp_path, drawing))[0])

    rows = drawing.count("BT") // 2
    assert re.findall(r"\b[ab]\d\b", content) == [
        f"{side}{row}" for row in range(rows) for side in "ab"
    ]


def _title(y: int, value: str, size: int = 14) -> str:
    return _text(50, y, value).replace("/F1 10", f"/F1 {size}")


@pytest.mark.parametrize(
    ("first", "second", "title"),
    [
        (_title(740, "Rules"), _title(740, "Travel"), "Travel"),
        (
            _title(740, "Rules"),
            _title(754, "Travel " + "m" * 40) + _title(738, "and hotels"),
            "Travel " + "m" * 40 + " and hotels",
        ),
        (_text(50, 740, "1.1 Rules"), _text(50, 740, "1.2 Travel"), "1.2 Travel"),
        # Read straight across, the layout does not see this one; pypdf does.
        (
            _title(740, "1.1 Rules"),
            _text(50, 740, "1.2 Travel")
            + _text(50, 100, "end")
            + _text(320, 740, "beside"),
            "1.2 Travel",
        ),
    ],
)
def test_a_heading_on_an_unclear_page_opens_its_section(
    tmp_path, first: str, second: str, title: str
) -> None:
    body = "".join(_text(50, 600 - 40 * n, f"Sentence {n}.") for n in range(3))
    path = _document(tmp_path, first + body, second + LONG_CELLS, body)

    source = read_document_file(path, document_name="", as_blocks=True)
    _, by_strategy = build_chunks(
        source.groups,
        document_name="",
        file_type=".pdf",
        count=len,
        blocks=source.blocks,
    )

    assert source.parse_report and source.blocks
    assert source.parse_report.warnings == ["pdf_columns_unclear:2"]
    assert [b.paragraph for b in source.blocks] == [*range(1, len(source.blocks) + 1)]
    paths = {
        (chunk.page_number, chunk.heading_path)
        for chunk in by_strategy[PASSAGE_V2_CHUNK_STRATEGY]
    }
    old = "1.1 Rules" if "1.1" in first else "Rules"
    assert paths == {(1, (old,)), (2, (title,)), (3, (title,))}


def test_rows_of_short_cells_stay_rows(tmp_path) -> None:
    path = tmp_path / "rows.pdf"
    drawing = "".join(
        _text(50, 700 - 14 * row, f"id{row}") + _text(320, 700 - 14 * row, f"no{row}")
        for row in range(6)
    )
    _draw(path, drawing.encode())

    blocks, report = parse_pdf(path)

    assert [block.text for block in blocks] == [f"id{n} no{n}" for n in range(6)]
    assert report["warnings"] == []


# --- untrusted files


def test_a_pdf_the_parser_fails_on_is_read_as_before(monkeypatch, tmp_path) -> None:
    path = tmp_path / "plain.pdf"
    _write_pages(path, ["Travel allowance", None, "Tier three 304"])
    before = read_document_file(path, document_name="", as_blocks=False)

    def fail(*_args, **_kwargs):
        raise PdfTextError("pdf_timeout")

    monkeypatch.setattr(ingestion, "parse_pdf", fail)
    after = read_document_file(path, document_name="", as_blocks=True)

    assert after.groups == before.groups
    assert after.blocks is None
    assert before.parse_report and after.parse_report
    assert (before.parse_report.parser, before.parse_report.warnings) == ("pypdf", [])
    assert after.parse_report.parser == "pypdf_fallback"
    assert after.parse_report.warnings == ["pdf_timeout"]
    assert after.parse_report.empty_pages == before.parse_report.empty_pages == [2]


def test_without_pdfplumber_a_pdf_is_still_read(monkeypatch, tmp_path) -> None:
    path = tmp_path / "plain.pdf"
    _write_text_pdf(path, "Quarterly revenue")
    script = tmp_path / "pdf_layout.py"
    source = Path(pdf_layout.__file__).read_text(encoding="utf-8")
    script.write_text(
        source.replace("import json\n", "import json\nimport sys\n", 1).replace(
            "import sys\n", "import sys\nsys.modules['pdfplumber'] = None\n", 1
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(pdf_blocks, "_LAYOUT_SCRIPT", script)

    source_text = read_document_file(path, document_name="", as_blocks=True)

    assert [group.content for group in source_text.groups] == ["Quarterly revenue"]
    assert source_text.parse_report
    assert source_text.parse_report.warnings == ["parser_dependency_unavailable"]


def test_no_service_loads_pdfplumber_itself() -> None:
    code = "import sys, app.main, app.tool_service.writes; print('pdfplumber' in sys.modules)"
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(pdf_blocks.__file__).parents[2],
    )
    assert completed.stdout.strip().splitlines()[-1] == "False"


def test_the_layout_process_prints_nothing_but_its_result(tmp_path) -> None:
    path = tmp_path / "odd.pdf"
    odd = b"BT /F1 12 Tf 72 700 Td (Quarterly revenue) Tj ET\n"
    odd += (b"(" + b"A" * 200_000 + b") w\n") * 10
    _draw(path, odd)

    completed = subprocess.run(
        [sys.executable, "-I", str(pdf_layout.__file__), str(path)],
        capture_output=True,
        check=True,
    )

    assert b"Quarterly revenue" in completed.stdout
    assert len(completed.stdout) < 10_000
    assert completed.stderr == b""


@pytest.mark.parametrize("password", ["secret", ""])
def test_an_encrypted_pdf_is_refused_with_the_same_code(tmp_path, password) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt(password, owner_password="owner")
    path = tmp_path / "encrypted.pdf"
    with path.open("wb") as target:
        writer.write(target)

    with pytest.raises(PdfTextError):
        parse_pdf(path)
    with pytest.raises(PdfTextError, match="pdf_encrypted"):
        read_document_file(path, document_name="", as_blocks=True)


def test_too_many_pages_are_refused_with_the_same_code(tmp_path) -> None:
    writer = PdfWriter()
    for _ in range(501):
        writer.add_blank_page(width=612, height=792)
    path = tmp_path / "long.pdf"
    with path.open("wb") as target:
        writer.write(target)

    for read in (
        parse_pdf,
        lambda p: read_document_file(p, document_name="", as_blocks=True),
    ):
        with pytest.raises(PdfTextError, match="pdf_page_budget_exceeded"):
            read(path)


def test_a_file_without_text_or_structure_is_refused(tmp_path) -> None:
    blank = tmp_path / "blank.pdf"
    _write_pages(blank, [None])
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n")

    with pytest.raises(PdfTextError, match="pdf_no_text"):
        read_document_file(blank, document_name="", as_blocks=True)
    with pytest.raises(PdfTextError, match="pdf_structure_invalid"):
        read_document_file(broken, document_name="", as_blocks=True)


def test_a_parser_that_hangs_is_killed(monkeypatch, tmp_path) -> None:
    started = tmp_path / "started"
    script = tmp_path / "slow.py"
    script.write_text(
        "import pathlib, sys, time\npathlib.Path(sys.argv[1]).touch()\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pdf_blocks, "_LAYOUT_SCRIPT", script)

    begin = time.monotonic()
    with pytest.raises(PdfTextError, match="pdf_timeout"):
        parse_pdf(started, timeout_seconds=5)

    assert started.exists()
    assert time.monotonic() - begin < 30


class _FakeTable:
    """A merged cell over a grid that thousands of small cells span."""

    def __init__(self, count: int, text: str) -> None:
        big = (0.0, 0.0, float(count), float(count))
        edge = [(float(n), float(n), n + 1.0, n + 1.0) for n in range(count)]
        self.rows = [type("Row", (), {"cells": [big, *edge]})]
        self._texts = [[text, *([""] * count)]]

    def extract(self) -> list[list[str]]:
        return self._texts


def test_merged_cells_cannot_multiply_beyond_the_limits() -> None:
    with pytest.raises(pdf_layout.LayoutError, match="pdf_text_budget_exceeded"):
        pdf_layout._table(_FakeTable(5000, "x"), pdf_layout._Budget())
    with pytest.raises(pdf_layout.LayoutError, match="pdf_text_budget_exceeded"):
        pdf_layout._table(_FakeTable(400, "x" * 1000), pdf_layout._Budget())


@pytest.mark.skipif(sys.platform == "win32", reason="no address-space limit there")
def test_a_pdf_that_eats_memory_kills_only_its_own_process() -> None:
    code = (
        f"import sys; sys.path.insert(0, {str(Path(pdf_layout.__file__).parent)!r})\n"
        "import pdf_layout; pdf_layout._limit_memory()\n"
        "try: bytearray(3 * 1024**3)\n"
        "except MemoryError: print('refused')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert completed.stdout.strip() == "refused"


# --- ingestion


class _FakeEmbedder:
    def count_tokens(self, text: str) -> int:
        return len(text) + 2

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 384 for _ in texts]


@pytest.mark.parametrize("on", [False, True])
def test_ingestion_changes_the_stored_text_only_with_the_switch(
    db_session, test_user, monkeypatch, on: bool
) -> None:
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _FakeEmbedder)
    # The same on a machine with Tesseract; test_pdf_ocr.py covers recognition.
    monkeypatch.setattr(ingestion, "_pdf_ocr", lambda _settings: None)
    document = _create_pending_document(db_session, test_user, f"pdf-blocks-{on}")
    document.name, document.file_type = "环保报告.pdf", ".pdf"
    document.file_path = str(_sample("P4"))
    db_session.flush()

    process_document_chunks(
        db=db_session,
        document=document,
        settings=get_settings().model_copy(update={"rag_index_passage_v2": on}),
    )

    assert document.status == "completed"
    assert document.content is not None
    assert document.content.startswith("# 星辰智造") == on
    # Both ways say which pages held nothing to read.
    report = DocumentOut.model_validate(document).parse_report
    assert report is not None
    assert (report.pages, report.empty_pages) == (5, [2, 4])
    assert report.parser == ("pdfplumber" if on else "pypdf")

    # Text put in the file's place has no pages to report.
    document.file_path, document.content = None, "改为手工录入的正文。"
    db_session.flush()
    process_document_chunks(db=db_session, document=document, settings=get_settings())
    assert document.parse_report is None


# The passages repeat column names: about 15,000 characters, 4,500 without them; the
# new chunks also repeat headings: 22,000 against 6,700.
@pytest.mark.parametrize("limit", [8000, 18_000])
def test_a_pdf_import_accepts_is_indexed_even_when_its_tables_exceed_the_limit(
    db_session, test_user, monkeypatch, limit: int
) -> None:
    """A refusal here would come after the new version replaced the old one."""
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _FakeEmbedder)
    monkeypatch.setattr(document_chunk, "MAX_PASSAGE_CHAR_LIMIT", limit)
    document = _create_pending_document(db_session, test_user, "pdf-over-limit")
    document.name, document.file_type = "台账.pdf", ".pdf"
    document.file_path = str(_sample("P2"))
    db_session.flush()
    settings = get_settings().model_copy(update={"rag_index_passage_v2": True})
    checked = read_document_groups(document, settings)
    check_passages(checked, document_name="台账", file_type=".pdf", with_blocks=True)

    process_document_chunks(db=db_session, document=document, settings=settings)

    assert document.status == "completed"
    assert document.content == "\n\n".join(group.content for group in checked)
    report = DocumentOut.model_validate(document).parse_report
    assert report is not None
    assert (report.parser, report.warnings) == (
        "pypdf_fallback",
        ["document_too_large"],
    )
