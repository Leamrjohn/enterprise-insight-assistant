import hashlib
import random
import time
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path

import pytest
from app.core.exceptions import DocumentTooLargeError
from app.modules.documents.ingestion import build_chunks, check_passages
from app.utils import document_chunk
from app.utils.document_blocks import (
    Block,
    parse_markdown,
    parse_plain_text,
    render_blocks,
)
from app.utils.document_chunk import (
    SUPPORTED_CHUNK_STRATEGIES,
    ChunkText,
    chunk_blocks,
    chunk_text_with_passages,
    chunk_text_with_sliding_window,
    paragraph_groups,
    split_paragraphs,
)

CORPUS = Path(__file__).resolve().parents[4] / "data" / "business_knowledge_base"


def _chunks(
    content: str, max_tokens: int = 160, **options
) -> tuple[list[ChunkText], list[ChunkText]]:
    settings = {"document_name": "", "count": len, "parent_chars": 600, **options}
    return chunk_blocks(parse_markdown(content), max_tokens=max_tokens, **settings)


def _children(content: str, max_tokens: int = 160, **options) -> list[ChunkText]:
    return _chunks(content, max_tokens, **options)[0]


def _table(columns: list[str], rows: list[list[str]]) -> str:
    lines = [columns, ["---"] * len(columns), *rows]
    return "\n".join(f"| {' | '.join(line)} |" for line in lines)


def _shape(content: str, parse=parse_markdown) -> list[tuple[str, str, int, int]]:
    return [(b.kind, b.text, b.level, b.paragraph) for b in parse(content)]


# Parsing


def test_markdown_blocks_keep_their_kind_and_paragraph_number() -> None:
    content = (
        "# 手册\n\n> 编号：DOC-1\n\n---\n\n"
        "## 退货 ##\n说明如下：\n- 甲\n  续行\n- 乙\n单位：万元\n"
        "| 区域 | 金额 |\n|:--|--:|\n| 华东 | a\\|b |\n结尾"
    )

    assert _shape(content) == [
        ("heading", "手册", 1, 1),
        ("quote", "> 编号：DOC-1", 0, 2),
        ("heading", "退货", 2, 4),
        ("paragraph", "说明如下：", 0, 4),
        ("list", "- 甲\n  续行\n- 乙", 0, 4),
        ("paragraph", "单位：万元", 0, 4),
        ("table", "| 区域 | 金额 |\n|---|---|\n| 华东 | a\\|b |", 0, 4),
        ("paragraph", "结尾", 0, 4),
    ]
    assert parse_markdown(content)[6].rows == (("区域", "金额"), ("华东", "a\\|b"))


def test_code_is_one_block_and_holds_no_headings_or_tables() -> None:
    content = "```sql\n# 不是标题\n\n| a |\n|---|\n```\n\n~~~\n没有结束\n\n## 标题"

    assert _shape(content) == [
        ("code", "```sql\n# 不是标题\n\n| a |\n|---|\n```", 0, 1),
        # A fence nobody closes does not swallow the headings after it.
        ("paragraph", "~~~\n没有结束", 0, 3),
        ("heading", "标题", 2, 4),
    ]


def test_heading_marks_may_miss_their_space_but_one_mark_may_not() -> None:
    assert _shape("##小节\n#1 机组\n####### 七个") == [
        ("heading", "小节", 2, 1),
        ("paragraph", "#1 机组\n####### 七个", 0, 1),
    ]


def test_closing_marks_go_but_a_mark_in_the_title_stays() -> None:
    lines = "## 小节 ##\n## C#\n## C# ##\n## # #"
    texts = [block.text for block in parse_markdown(lines)]
    assert texts == ["小节", "C#", "C#", "#"]


def test_heading_with_a_long_gap_is_parsed_quickly() -> None:
    gap = " " * 50_000
    begin = time.perf_counter()
    (block,) = parse_markdown(f"# 甲{gap}乙")
    # Quadratic matching took over ten seconds here.
    assert time.perf_counter() - begin < 2
    assert block.text == f"甲{gap}乙"


@pytest.mark.parametrize("dashes", ["| - | - |", "| -- | - |", "| - |  |"])
def test_row_of_dashes_is_data_and_starts_no_table(dashes: str) -> None:
    rows = "| 甲 | 正常 |\n| 乙 | 正常 |"
    table = f"| 客户 | 状态 |\n| - | - |\n{rows}\n{dashes}\n| 丙 | 停用 |"

    (block,) = parse_markdown(table)
    cells = tuple(cell.strip() for cell in dashes.strip("|").split("|"))
    assert block.rows[3:] == (cells, ("丙", "停用"))
    # A drawn separator below new names still starts another table.
    other = "| 产品 | 库存 |\n|---|---|\n| 丁 | 充足 |"
    assert len(parse_markdown(f"{table}\n{other}")) == 2


def test_blank_line_with_spaces_does_not_start_a_paragraph() -> None:
    assert [b.paragraph for b in parse_markdown("甲\n \n乙\n\n丙")] == [1, 1, 2]


def test_plain_text_numbers_its_headings_only_without_markdown_ones() -> None:
    content = (
        "第一章 总则\n本章正文。\n\n一、目的\n\n1.1 范围\n适用全员。\n"
        "二、本条以句号结尾，是正文。\n3.5%\n1.1.1 细则"
    )

    assert _shape(content, parse_plain_text) == [
        ("heading", "第一章 总则", 2, 1),
        ("paragraph", "本章正文。", 0, 1),
        ("heading", "一、目的", 3, 2),
        ("heading", "1.1 范围", 4, 3),
        ("paragraph", "适用全员。\n二、本条以句号结尾，是正文。\n3.5%", 0, 3),
        ("heading", "1.1.1 细则", 5, 3),
    ]
    marked = f"# 手册\n\n{content}"
    assert parse_plain_text(marked) == parse_markdown(marked)


def test_rendered_blocks_parse_back_to_one_paragraph_each() -> None:
    blocks = [
        Block("heading", "手册", 1, level=1),
        Block("paragraph", "正文。", 2),
        Block("list", "- 甲\n- 乙", 3),
        Block(
            "table", "| a | b |\n|---|---|\n| 1 |  |", 4, rows=(("a", "b"), ("1", ""))
        ),
        Block("quote", "> 引用", 5),
        Block("code", "```\nx = 1\n```", 6),
    ]

    assert parse_markdown(render_blocks(blocks)) == blocks


# The problems of plan section 1.2: the old function is wrong, the new one is right.


def test_problem_3_long_header_does_not_cut_a_row_into_letters() -> None:
    columns = [f"二〇二五年第{i}季度华东区域含税净销售额" for i in range(1, 9)]
    content = _table(columns, [[str(1000 + i) for i in range(8)]])

    assert len(chunk_text_with_passages(content)) > 50
    children = _children(content)
    assert len(children) <= 4
    text = "\n".join(child.content for child in children)
    assert all(f"{name}：{1000 + i}" in text for i, name in enumerate(columns))


def test_problem_4_a_row_is_never_cut_inside_a_cell() -> None:
    columns = [f"二〇二五年第{i}季度华东区域净销售额" for i in range(1, 7)]
    row = [str(1000000 + i) for i in range(6)]
    content = _table(columns, [row])
    pairs = [f"{name}：{value}" for name, value in zip(columns, row)]

    old = [chunk.content for chunk in chunk_text_with_passages(content)]
    assert not all(any(value in text for text in old) for value in row)
    new = [child.content for child in _children(content)]
    assert all(any(pair in text for text in new) for pair in pairs)
    # Every piece still says whose numbers these are.
    assert all(pairs[0] in text for text in new)


def test_problem_5_table_below_its_unit_keeps_unit_and_header() -> None:
    table = _table(["客户", "金额"], [[f"客户{i}", str(i)] for i in range(30)])
    content = f"# 表\n\n单位：万元\n{table}"

    old = chunk_text_with_passages(content)
    assert sum("| 客户 | 金额 |" in chunk.content for chunk in old) == 1
    new = _children(content)
    assert len(new) > 1
    assert all("单位：万元\n| 客户 | 金额 |\n" in child.content for child in new)
    assert [child.block_types for child in new] == [("table",)] * len(new)


def test_problem_6_label_has_no_identifiers_of_other_rows() -> None:
    rows = [[f"CUST-{i:04d}", str(i)] for i in range(1, 60)]
    content = f"# 客户表\n\n{_table(['客户', '金额'], rows)}"

    old = next(
        c.content for c in chunk_text_with_passages(content) if "CUST-0054" in c.content
    )
    assert "CUST-0001" in old
    new = next(c.content for c in _children(content) if "CUST-0054" in c.content)
    assert "CUST-0001" not in new
    # Up to three identifiers can stand for the whole document, so they stay.
    own = _children("# 评估\n\n编号 SUP-012。\n\n## 质量\n\n评分 4.2。")
    assert own[-1].content == "评估｜SUP-012｜质量\n评分 4.2。"


def test_problem_7_label_tells_apart_sections_with_the_same_name() -> None:
    content = (
        "# 手册\n\n## 华东区\n\n### 退货\n\n7 天内。\n\n"
        "## 华北区\n\n### 退货\n\n15 天内。"
    )

    old = [chunk.content.split("\n")[0] for chunk in chunk_text_with_passages(content)]
    assert old == ["手册｜退货", "手册｜退货"]
    new = _children(content)
    assert [child.content for child in new] == [
        "手册｜华东区 > 退货\n7 天内。",
        "手册｜华北区 > 退货\n15 天内。",
    ]
    assert new[0].heading_path == ("手册", "华东区", "退货")


def test_problem_8_quote_and_the_text_after_it_are_kept() -> None:
    content = "# 制度\n\n> 适用范围：全员\n正文第一条。\n\n---\n正文第二条。"

    assert chunk_text_with_passages(content) == []
    assert [child.content for child in _children(content)] == [
        "制度\n> 适用范围：全员\n正文第一条。\n正文第二条。"
    ]


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_problem_9_other_newlines_change_nothing(newline: str) -> None:
    content = "# 手册\n\n## 退货\n\n7 天内。\n\n## 换货\n\n15 天内。"
    other = content.replace("\n", newline)

    assert chunk_text_with_passages(other) != chunk_text_with_passages(content)
    assert _chunks(other) == _chunks(content)


# Chunking rules


def test_cut_list_repeats_the_line_that_introduces_it() -> None:
    items = "\n".join(f"{i}. 第{i}条要求必须在规定的时间内完成" for i in range(1, 21))
    for gap in ("\n", "\n\n"):
        children = _children(f"# 制度\n\n总述。报销要求如下：{gap}{items}")

        assert len(children) > 2
        assert all("报销要求如下：" in child.content for child in children)
        assert sum("总述。" in child.content for child in children) == 1


def test_overlong_paragraph_is_cut_at_sentences_and_only_there_overlaps() -> None:
    sentences = [f"第{i}句说明了一件具体的事情。" for i in range(30)]
    content = f"# 制度\n\n{''.join(sentences)}\n\n短段落。"

    plain = [child.content.split("\n", 1)[1] for child in _children(content)]
    assert "".join(plain).replace("\n", "") == "".join(sentences) + "短段落。"
    assert all(text.endswith("。") for text in plain)

    children = _children(content, overlap_sentences=1)
    bodies = [child.content.split("\n", 1)[1] for child in children]
    for before, after in pairwise(bodies):
        assert after.startswith(before.split("。")[-2] + "。")
    assert sum("短段落。" in body for body in bodies) == 1
    assert all(len(child.content) <= 160 for child in children)


def test_code_is_kept_whole_or_cut_between_lines() -> None:
    lines = [f"SELECT a{i}; SELECT b{i}" for i in range(20)]
    children = _children("\n".join(["```", *lines, "```"]), document_name="脚本")

    assert len(children) > 1
    kept = [line for c in children for line in c.content.split("\n")[1:]]
    assert kept == ["```", *lines, "```"]


def test_long_cell_is_cut_at_sentences_under_its_row_and_column() -> None:
    note = "".join(f"第{i}条说明内容。" for i in range(60))
    children = _children(_table(["编号", "说明"], [["A-1", note], ["A-2", "短"]]))

    long = [child.content for child in children if "说明内容" in child.content]
    assert len(long) > 3
    assert all("编号：A-1；说明：第" in text for text in long)
    assert "| A-2 | 短 |" in children[-1].content


def test_long_names_and_keys_give_way_before_the_limit_does() -> None:
    columns = ["很长的行头名称" * 20, *(f"{'很长的列名' * 20}{i}" for i in range(1, 4))]
    row = ["客户甲" * 40, "101", "102", "值很长。" * 80]
    blocks = f"# {'很长的标题' * 20}\n\n## 小节\n\n表名\n{_table(columns, [row])}"

    children, parents = _chunks(blocks, 96)

    assert all(len(child.content) <= 96 for child in children)
    for index in (1, 2):
        text = next(c.content for c in children if f"：10{index}" in c.content)
        assert f"{index}：10{index}" in text and "：客户甲" in text and "…" in text
    # Only the pieces to search are shortened.
    assert any(all(cell in parent.content for cell in row) for parent in parents)


def test_label_drops_outer_headings_before_the_nearest_one() -> None:
    content = "# 手册\n\n## 一个相当长的中间层级名称\n\n### 退货\n\n7 天内。"

    children = _children(content, 48)

    assert children[-1].content == "手册｜退货\n7 天内。"
    # The heading that no label shows can still be found.
    assert "一个相当长的中间层级名称" in children[0].content


def test_heading_is_searchable_when_its_table_has_no_room_for_it() -> None:
    names = ["很长的列名" * 9, "另一列名称" * 9]
    content = f"# 手册\n\n## 华东区\n\n### 退货细则\n\n{_table(names, [['甲', '7天']])}"

    children, parents = _chunks(content, 48)

    assert children[0].content == "手册｜华东区 > 退货细则\n退货细则"
    assert all(child.content.startswith("手册\n") for child in children[1:])
    assert {child.parent_index for child in children} == {0} and len(parents) == 1
    assert all(len(child.content) <= 48 for child in children)


def test_pages_split_children_but_not_parents() -> None:
    rows = (("客户", "金额"), *((f"客户{i}", str(i)) for i in range(1, 9)))
    blocks = [
        Block("paragraph", "第三页正文。" * 10, 1, page=3),
        Block("table", "表", 2, page=3, rows=rows, row_pages=(3,) * 5 + (4,) * 4),
        Block("paragraph", "第四页正文。" * 10, 3, page=4, ocr=True),
    ]

    children, parents = chunk_blocks(
        blocks, document_name="册", max_tokens=160, count=len, parent_chars=600
    )

    assert [(c.page_number, c.page_end) for c in children] == [(3, 3)] * 2 + [
        (4, 4)
    ] * 2
    assert [(t.row_start, t.row_end) for c in children for t in c.tables] == [
        (1, 4),
        (5, 8),
    ]
    assert [c.ocr for c in children] == [False, False, False, True]
    (parent,) = parents
    assert (parent.page_number, parent.page_end, parent.ocr) == (3, 4, True)
    assert parent.block_types == ("paragraph", "table")
    assert {child.parent_index for child in children} == {0}


def test_no_parent_when_it_would_only_repeat_its_child() -> None:
    content = "# 手册\n\n## 退货\n\n7 天内。"
    children, parents = _chunks(content)
    assert parents == [] and children[0].parent_index is None

    table = "单位：元\n| a |\n|---|\n| 1 |"
    assert _chunks(table)[1] == []
    children, parents = _chunks(f"{content}\n\n{table}")
    assert [child.parent_index for child in children] == [0, 0]
    assert [parent.content for parent in parents] == [f"手册｜退货\n7 天内。\n{table}"]


def test_long_column_names_are_whole_once_and_do_not_multiply() -> None:
    name = "长" * 400_000
    page = _table([name, "数量"], [["甲", str(row)] for row in range(9000)])
    started = time.monotonic()
    children, parents = _chunks(page, max_tokens=128, parent_chars=600)
    assert time.monotonic() - started < 30
    assert sum(name in parent.content for parent in parents) == 1
    assert sum(len(chunk.content) for chunk in (*children, *parents)) < 3 * len(page)
    # The later parts still say which columns they are of.
    assert all("长" in p.content and "数量" in p.content for p in parents)
    assert parents[-1].tables[-1].row_end == 9000


@pytest.mark.parametrize("many", [False, True], ids=["one_long", "many_names"])
def test_a_long_header_is_not_read_again_for_every_part(many: bool) -> None:
    def seconds(size: int) -> float:
        names = ["列名"] * (size // 5) if many else ["长" * size, "数量"]
        rows = [["甲", str(row)] for row in range(size // 10)]
        blocks = parse_markdown(_table(names, rows))
        options = {"document_name": "", "count": len, "parent_chars": 600}
        taken = []
        for _ in range(2):
            started = time.process_time()
            chunk_blocks(blocks, max_tokens=128, **options)
            taken.append(time.process_time() - started)
        return min(taken)

    # In proportion it is 4 times; reading the header for every part, 16 times.
    assert seconds(400_000) < 9 * seconds(100_000)


def test_ordinary_column_names_are_repeated_whole() -> None:
    columns = [f"第{number}个比较长的列名" for number in range(1, 13)]
    rows = [[f"{row}行{column}" for column in range(12)] for row in range(40)]
    _, parents = _chunks(_table(columns, rows), max_tokens=128, parent_chars=600)
    assert len(parents) > 3
    assert all(column in p.content for column in columns for p in parents)


def test_long_headings_do_not_multiply() -> None:
    page = f"# {'题' * 300_000}\n\n" + "## 甲\n\n乙\n\n" * 3000
    started = time.monotonic()
    children, parents = _chunks(page, max_tokens=128, parent_chars=600)
    assert time.monotonic() - started < 30
    for chunk in (*children, *parents):
        assert len(chunk.content) + sum(map(len, chunk.heading_path)) < 1000
    # Cut in the labels, the title is whole as text.
    assert sum(chunk.content.count("题") for chunk in parents) >= 300_000


def test_many_headings_with_one_name_are_chunked_quickly() -> None:
    started = time.monotonic()
    children, _ = _chunks("## 甲\n\n" * 30_000 + "乙")
    assert time.monotonic() - started < 30
    assert [chunk.content for chunk in children] == ["甲\n乙"]


def test_heading_repeated_after_another_section_is_kept_as_text() -> None:
    children, _ = _chunks("## 甲\n\n## 丙\n\n正文\n\n## 甲\n\n乙")
    assert [chunk.content for chunk in children] == [
        "甲\n甲",
        "丙\n正文",
        "甲\n乙",
    ]


def test_passages_and_windows_of_huge_text_are_quick_and_bounded() -> None:
    page = _table(["长" * 1_000_000, "数量"], [["甲", "1"]] * 90)
    with pytest.raises(DocumentTooLargeError):
        chunk_text_with_passages(page)
    assert chunk_text_with_passages(_table(["名称", "数量"], [["甲", "1"]] * 90))

    started = time.monotonic()
    pieces = chunk_text_with_passages("长" * 1_000_000)
    assert "".join(piece.content for piece in pieces) == "长" * 1_000_000
    windows = chunk_text_with_sliding_window("甲\n\n" * 50_000)
    assert windows[-1].paragraph_end == 50_000
    assert time.monotonic() - started < 30


@pytest.mark.parametrize("content", ["", " \n\n\t\n", "---\n\n***", "|---|\n|---|"])
def test_empty_input_gives_nothing(content: str) -> None:
    assert _chunks(content) == ([], [])


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("# 只有标题", "只有标题\n只有标题"),
        ("没有标题。", "没有标题。"),
        ("| 客户 | 金额 |\n|---|---|", "| 客户 | 金额 |\n|---|---|"),
    ],
)
def test_lone_pieces_are_still_searchable(content: str, expected: str) -> None:
    (child,), parents = _chunks(content)
    assert child.content == expected and parents == []


def test_overlong_header_without_rows_is_kept_as_text() -> None:
    columns = [f"第{i}列的名称" for i in range(60)]
    children = _children(_table(columns, []))
    text = "".join(child.content for child in children)
    assert len(children) > 1 and all(name in text for name in columns)


def test_blank_blocks_and_tables_are_skipped() -> None:
    blocks = [Block("table", "", 1), Block("table", "|  |", 2, rows=(("",),))]
    blocks.append(Block("paragraph", " ", 3))
    options = {"document_name": "", "max_tokens": 96, "count": len}
    assert chunk_blocks(blocks, parent_chars=400, **options) == ([], [])


@pytest.mark.parametrize(
    "bad", [{"max_tokens": 47}, {"parent_chars": 0}, {"overlap_sentences": -1}]
)
def test_impossible_bounds_are_rejected(bad: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="bounds"):
        _chunks("正文", **bad)


# Any input


def _expanding_count(text: str) -> int:
    """Like the real tokenizer: two extra tokens, and characters that cost several."""
    return 2 + sum(4 if char == "㍿" else 1 for char in text if not char.isspace())


def _random_document(rng: random.Random) -> str:
    serial = iter(range(100_000))

    def words(longest: int) -> str:
        ends = ["。", "；", "", " ", "㍿"]
        return "".join(
            f"第{next(serial):05d}句{'内容' * rng.choice([0, 1, 4, 40])}{rng.choice(ends)}"
            for _ in range(rng.randint(1, longest))
        )

    def table() -> str:
        width = rng.choice([1, 2, 5, 12])
        long = rng.choice([1, 1, 12])
        columns = [f"列{next(serial):05d}{'名称' * long}" for _ in range(width)]
        rows = [
            [
                rng.choice(["", f"{next(serial):05d}", words(1), words(9)])
                for _ in range(rng.choice([width, width, width + 1, max(width - 1, 1)]))
            ]
            for _ in range(rng.choice([0, 1, 4, 30]))
        ]
        return _table(columns, rows)

    def part() -> str:
        return rng.choice(
            [
                lambda: (
                    f"{'#' * rng.randint(1, 6)} 标题{next(serial):05d}{'长' * rng.choice([0, 0, 90])}"
                ),
                lambda: words(20),
                lambda: words(2) + "如下：",
                lambda: "\n".join(f"- {words(3)}" for _ in range(rng.randint(1, 12))),
                lambda: f"> {words(4)}",
                lambda: f"```\n{words(3)}\n\n{words(3)}\n```",
                table,
                lambda: "---",
            ]
        )()

    return "".join(
        part() + rng.choice(["\n\n", "\n\n", "\n", "\r\n\r\n", "\n \n"])
        for _ in range(rng.randint(1, 14))
    )


def _assert_holds(
    content: str, max_tokens: int, count: Callable[[str], int], overlap: int
) -> None:
    blocks = parse_markdown(content)
    children, parents = chunk_blocks(
        blocks,
        document_name="资料",
        max_tokens=max_tokens,
        count=count,
        parent_chars=400,
        overlap_sentences=overlap,
    )
    assert all(count(child.content) <= max_tokens for child in children)

    # Nothing is lost: what the blocks say comes back in order.  Column names may
    # be shortened, and headings are looked for on their own below.
    found = iter("".join("".join(child.content for child in children).split()))
    for block in blocks:
        text = block.text
        if block.kind == "heading":
            assert any(
                block.text in part.content or block.text[:7] in part.content
                for part in children
            )
            continue
        if block.kind == "table":
            text = "".join(cell for row in block.rows[1:] for cell in row)
        assert all(char in found for char in "".join(text.split())), block

    tables = [block for block in blocks if block.kind == "table"]
    for child in children:
        for held in child.tables:
            table = tables[held.table - 1]
            # The rest of a name may be cut, or replaced by its column number.
            names = [*(name[:2] for name in table.rows[0]), "列）："]
            assert any(name in child.content for name in names)
        assert len(child.tables) <= 1
        assert 1 <= child.paragraph_start <= child.paragraph_end
        if child.parent_index is None:
            continue
        parent = parents[child.parent_index]
        assert parent.paragraph_start <= child.paragraph_start
        assert child.paragraph_end <= parent.paragraph_end
        assert child.heading_path == parent.heading_path
        for held in child.tables:
            assert any(
                held.table == whole.table
                and whole.row_start <= held.row_start <= held.row_end <= whole.row_end
                for whole in parent.tables
            )
    indexes = [c.parent_index for c in children if c.parent_index is not None]
    assert indexes == sorted(indexes) and set(indexes) == set(range(len(parents)))
    total = len(split_paragraphs(content.replace("\r\n", "\n")))
    assert all(chunk.paragraph_end <= total for chunk in (*children, *parents))


@pytest.mark.parametrize("seed", range(100))
def test_any_document_keeps_every_rule(seed: int) -> None:
    content = _random_document(random.Random(seed))
    for max_tokens in (48, 96, 160):
        _assert_holds(content, max_tokens, len, seed % 3)
        _assert_holds(content, max_tokens, _expanding_count, 0)


def test_corpus_keeps_every_rule_and_its_passage_v1_bytes() -> None:
    digest = hashlib.sha256()
    paths = sorted(CORPUS.rglob("*.md"), key=lambda path: path.as_posix())
    assert len(paths) == 154
    for path in paths:
        content = path.read_text(encoding="utf-8-sig")
        _assert_holds(content, 96, len, 0)
        for chunk in chunk_text_with_passages(content, document_name=path.stem):
            fields = (chunk.content, chunk.paragraph_start, chunk.paragraph_end)
            digest.update(repr(fields).encode())
    # Reports cite passage_v1 rows by their text: a new digest breaks them.
    assert (
        digest.hexdigest()
        == "86042f12a6d85a1105cfd1a7084d47767017216854f831b0832ff984febc49e4"
    )


def test_parents_are_not_searchable() -> None:
    assert "passage_v2" in SUPPORTED_CHUNK_STRATEGIES
    assert "section_v1" not in SUPPORTED_CHUNK_STRATEGIES


def _many_sections(count: int) -> str:
    """Little text under a long title, which every chunk repeats."""
    return "\n\n".join(["# " + "长" * 200, *["## 甲\n\n乙"] * count])


def test_blocks_within_the_limits_are_cut_as_without_them() -> None:
    content = _many_sections(20) + "\n\n" + _table(["名称", "数量"], [["甲", "1"]] * 90)
    free = _chunks(content)
    assert free[1]
    size = max(
        sum(len(c.content) + sum(map(len, c.heading_path)) for c in chunks)
        for chunks in free
    )
    assert _chunks(content, char_limit=size) == free
    with pytest.raises(DocumentTooLargeError):
        _chunks(content, char_limit=size - 1)


def test_children_and_parents_are_each_limited_in_number(monkeypatch) -> None:
    content = "\n\n".join(f"## {n}\n\n{'甲乙丙。' * 60}" for n in range(5))
    children, parents = _chunks(content)
    assert len(children) > len(parents) == 5
    monkeypatch.setattr(document_chunk, "MAX_PASSAGES", len(children))
    assert _chunks(content, char_limit=10**6) == (children, parents)
    monkeypatch.setattr(document_chunk, "MAX_PASSAGES", len(children) - 1)
    with pytest.raises(DocumentTooLargeError):
        _chunks(content, char_limit=10**6)


@pytest.mark.parametrize("count", [len, lambda text: len(text) // 4 + 1])
@pytest.mark.parametrize("sections", [5, 200])
def test_the_check_before_indexing_agrees_with_indexing(
    monkeypatch, count, sections: int
) -> None:
    """Whatever the model counts: the API checks an edit without the model."""
    monkeypatch.setattr(document_chunk, "MIN_PASSAGE_CHAR_LIMIT", 5000)
    groups = paragraph_groups(_many_sections(sections))
    options = {"document_name": "手册", "file_type": ".md"}
    # The older chunks alone are within the limit either way.
    check_passages(groups, **options)
    build_chunks(groups, **options)
    if sections == 5:
        check_passages(groups, **options, with_blocks=True)
        assert build_chunks(groups, **options, count=count)[1]["passage_v2"]
        return
    with pytest.raises(DocumentTooLargeError):
        check_passages(groups, **options, with_blocks=True)
    with pytest.raises(DocumentTooLargeError):
        build_chunks(groups, **options, count=count)


def test_long_list_of_short_sections_is_still_accepted_as_blocks() -> None:
    groups = paragraph_groups("## 编号\n\n说明一二三四五六七八\n\n" * 40_000)
    check_passages(groups, document_name="清单", file_type=".md", with_blocks=True)
