import random
import subprocess
import time
from pathlib import Path

import pytest
from app.core.exceptions import DocumentTooLargeError
from app.core.text import strip_invisible_chars
from app.utils import pdf_text
from app.utils.document_chunk import (
    MAX_PASSAGE_COLUMN_CHARS,
    PASSAGE_CHUNK_STRATEGY,
    SLIDING_WINDOW_CHUNK_STRATEGY,
    ChunkText,
    chunk_file,
    chunk_text_for_strategy,
    chunk_text_with_metadata,
    chunk_text_with_passages,
    paragraph_groups,
    passage_char_limit,
    split_paragraph_groups,
    split_paragraphs,
)
from app.utils.pdf_text import PdfTextError, extract_pdf_pages_text, extract_pdf_text
from pypdf import PdfWriter
from tests.unit.input_artifacts.test_parser import _write_text_pdf


def test_chunk_file_preserves_paragraph_ranges(tmp_path) -> None:
    source = tmp_path / "report.txt"
    source.write_text("标题\n第一段\n\n第二段\n\n第三段", encoding="utf-8")

    chunks = chunk_file(source, include_metadata=True)

    assert chunks == [ChunkText("标题\n第一段\n\n第二段\n\n第三段", 1, 3)]


def test_chunk_file_splits_long_paragraph_without_losing_its_range(tmp_path) -> None:
    source = tmp_path / "report.txt"
    source.write_text(
        " ".join(f"word-{index}" for index in range(513)), encoding="utf-8"
    )

    chunks = chunk_file(source, include_metadata=True)

    assert [chunk.paragraph_start for chunk in chunks] == [1, 1]
    assert [chunk.paragraph_end for chunk in chunks] == [1, 1]
    assert [len(chunk.content.split()) for chunk in chunks] == [512, 1]


def test_sliding_window_strategy_bounds_unspaced_chinese_text_with_overlap() -> None:
    content = "第一段。" + "甲" * 950 + "\n\n第二段。" + "乙" * 950

    chunks = chunk_text_for_strategy(content, SLIDING_WINDOW_CHUNK_STRATEGY)

    assert len(chunks) >= 3
    assert all(len(chunk.content) <= 900 for chunk in chunks)
    assert chunks[0].paragraph_start == 1
    assert chunks[-1].paragraph_end == 2
    assert chunks[0].content[-120:] in chunks[1].content


def test_passages_bound_chinese_text_that_has_no_spaces() -> None:
    content = "# 制度\n\n" + "。".join(["这是一段没有空格的中文内容"] * 60) + "。"

    chunks = chunk_text_with_passages(content)

    assert len(chunks) > 1
    assert all(len(chunk.content) <= 160 + 10 for chunk in chunks)


def test_every_passage_says_which_document_and_section_it_came_from() -> None:
    content = (
        "# 供应商评估-深圳传动\n\n> 文档编号：DOC-SE-0004\n\n# 年度评估报告\n\n"
        "## 一、概况\n\n深圳传动（供应商编码：SUP-012）位于深圳。\n\n"
        "## 二、质量\n\n本年度质量评分为 4.20/5.0。"
    )

    chunks = chunk_text_with_passages(content)

    quality = next(chunk for chunk in chunks if "4.20" in chunk.content)
    assert "供应商评估-深圳传动" in quality.content
    assert "SUP-012" in quality.content
    assert "二、质量" in quality.content
    assert "一、概况" not in quality.content


def test_passages_do_not_carry_one_documents_title_into_the_next() -> None:
    content = (
        "# 甲公司报告\n\n编号 SUP-001 的内容。\n\n# 乙公司报告\n\n编号 SUP-002 的内容。"
    )

    first, second = chunk_text_with_passages(content)

    assert "甲公司报告" in first.content and "SUP-002" not in first.content
    assert "乙公司报告" in second.content and "SUP-001" not in second.content


def test_each_piece_of_a_cut_table_keeps_its_header() -> None:
    rows = "\n".join(f"| 客户{i} | {i} |" for i in range(40))
    content = f"# 表\n\n| 客户 | 金额 |\n|---|---|\n{rows}"

    chunks = chunk_text_with_passages(content)

    assert len(chunks) > 1
    assert all("| 客户 | 金额 |" in chunk.content for chunk in chunks)
    assert "| 客户39 | 39 |" in chunks[-1].content


def test_passage_labels_write_months_both_ways() -> None:
    content = "# 2025年07月经营月度事实包\n\n2025年07月已交付订单：147 笔。"
    october = "# 2025年10月经营月度事实包\n\n已交付订单：154 笔。"

    chunk = chunk_text_with_passages(content)[0]

    label, body = chunk.content.split("\n", 1)
    assert "2025年7月（2025年07月）经营月度事实包" in label
    # Only the generated label changes; the document's own words stay as written.
    assert body == "2025年07月已交付订单：147 笔。"
    assert "2025年10月" in chunk_text_with_passages(october)[0].content


def test_passage_label_says_a_title_once_when_it_is_also_the_heading() -> None:
    chunk = chunk_text_with_passages("# 差旅制度\n\n住宿标准每晚 500 元。")[0]

    assert chunk.content.split("\n", 1)[0] == "差旅制度"


def test_passages_keep_paragraph_numbers_and_every_line_of_the_body() -> None:
    content = "# 题\n\n第一段内容。\n\n第二段内容。"

    chunks = chunk_text_with_passages(content)

    assert (chunks[0].paragraph_start, chunks[-1].paragraph_end) == (2, 3)
    assert "第一段内容。" in chunks[0].content
    assert "第二段内容。" in chunks[-1].content


def test_document_name_stands_in_for_a_missing_title_only() -> None:
    untitled = "第一条 适用范围。\n\n" + "三类城市 304 80 40\n" * 40
    chunks = chunk_text_with_passages(untitled, document_name="差旅费报销管理办法")
    assert len(chunks) > 2
    assert all(chunk.content.startswith("差旅费报销管理办法\n") for chunk in chunks)

    # Subheadings without an H1 keep the document name as the top-level title.
    subheaded = "## 住宿标准\n\n每晚 500 元。"
    assert chunk_text_with_passages(subheaded, document_name="差旅制度") == [
        ChunkText("差旅制度｜住宿标准\n每晚 500 元。", 2, 2)
    ]

    # A title anywhere, even after a preamble, leaves the result unchanged.
    titled = "前言内容。\n\n# 差旅制度\n\n住宿标准每晚 500 元。"
    assert chunk_text_with_passages(
        titled, document_name="文件名"
    ) == chunk_text_with_passages(titled)


def test_a_passage_never_spans_two_pages() -> None:
    content = "合同 HT-001 第一页\n\n第一页末\n\n第三页"

    chunks = chunk_text_with_passages(content, pages=[1, 1, 3])

    assert chunks == [
        ChunkText("HT-001\n合同 HT-001 第一页\n第一页末", 1, 2, 1),
        ChunkText("HT-001\n第三页", 3, 3, 3),
    ]


@pytest.mark.parametrize("bad_pages", [[], [1], [1, 2, 3], [0, 1], [-1, 1]])
def test_passage_chunking_rejects_mismatched_or_non_positive_pages(bad_pages) -> None:
    with pytest.raises(ValueError):
        chunk_text_with_passages("第一段\n\n第二段", pages=bad_pages)


def test_empty_text_has_no_passages_and_the_strategy_is_registered() -> None:
    assert chunk_text_with_passages(" \n\n ") == []
    assert chunk_text_for_strategy("# 题\n\n内容。", PASSAGE_CHUNK_STRATEGY)


def test_front_matter_with_text_does_not_swallow_the_first_real_document() -> None:
    content = (
        "# 资料汇编\n\n## 保密声明\n本文件仅供内部使用。\n\n"
        "# 2024年1月事实包\n\n销售额 100 元。"
    )

    chunks = chunk_text_with_passages(content)

    answer = next(chunk for chunk in chunks if "销售额" in chunk.content)
    assert "2024年1月事实包" in answer.content
    assert "资料汇编" not in answer.content


def test_chunk_file_strips_utf8_bom_so_markdown_titles_work(tmp_path) -> None:
    source = tmp_path / "policy.md"
    source.write_bytes("\ufeff# 差旅制度\n\n住宿标准每晚 500 元。".encode())

    chunks = chunk_file(source, include_metadata=True)
    assert chunks == [ChunkText("# 差旅制度\n\n住宿标准每晚 500 元。", 1, 2)]

    passages = chunk_text_with_passages("\n\n".join(chunk.content for chunk in chunks))
    assert passages[0].content == "差旅制度\n住宿标准每晚 500 元。"


@pytest.mark.parametrize(
    ("raw_bytes", "exc_type"),
    [
        ("新制度正文".encode("gbk"), UnicodeDecodeError),
        (b"hello\x00world", ValueError),
        (b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n", ValueError),
    ],
)
def test_chunk_file_rejects_unreadable_text_content(
    tmp_path, raw_bytes: bytes, exc_type: type[Exception]
) -> None:
    source = tmp_path / "bad.txt"
    source.write_bytes(raw_bytes)

    with pytest.raises(exc_type):
        chunk_file(source, include_metadata=True)


def test_chunk_file_accepts_layout_control_characters(tmp_path) -> None:
    source = tmp_path / "report.txt"
    text = "第一页\t金额\n\n\f第二页\v换行\x1b[0m"
    source.write_bytes(text.encode())

    chunks = chunk_file(source)

    assert chunks == ["第一页\t金额\n\n第二页\v换行\x1b[0m"]


def _make_multipage_pdf(tmp_path, pages: list[str | None]):
    writer = PdfWriter()
    for index, text in enumerate(pages):
        if text is None:
            writer.add_blank_page(width=612, height=792)
            continue
        page_path = tmp_path / f"page-{index}.pdf"
        _write_text_pdf(page_path, text)
        writer.append(page_path)
    out = tmp_path / "multi.pdf"
    with out.open("wb") as target:
        writer.write(target)
    return out


def test_extract_pdf_pages_text_keeps_blank_pages_so_page_numbers_hold(
    tmp_path,
) -> None:
    pdf_path = _make_multipage_pdf(tmp_path, ["First page", None, "Third page"])

    extracted = extract_pdf_pages_text(pdf_path)

    assert extracted == ["First page", "", "Third page"]
    assert extract_pdf_text(pdf_path) == "First page\n\nThird page"
    chunks = chunk_file(pdf_path, include_metadata=True)
    assert chunks == [
        ChunkText("First page", 1, 1, 1),
        ChunkText("Third page", 2, 2, 3),
    ]


def test_extract_pdf_text_and_chunk_file_support_real_pdf_and_legacy_text_pdf(
    tmp_path,
) -> None:
    pdf_path = _make_multipage_pdf(tmp_path, ["Quarterly revenue", "Net margin"])

    extracted = extract_pdf_text(pdf_path)
    assert extracted == "Quarterly revenue\n\nNet margin"
    chunks = chunk_file(pdf_path, include_metadata=True)
    assert chunks == [
        ChunkText("Quarterly revenue", 1, 1, 1),
        ChunkText("Net margin", 2, 2, 2),
    ]
    assert chunk_file(pdf_path) == ["Quarterly revenue", "Net margin"]

    legacy_pdf = tmp_path / "legacy.pdf"
    legacy_pdf.write_text("旧制度第一段\n\n旧制度第二段", encoding="utf-8")
    assert chunk_file(legacy_pdf, include_metadata=True) == [
        ChunkText("旧制度第一段\n\n旧制度第二段", 1, 2)
    ]


@pytest.mark.parametrize(
    ("limits", "reason"),
    [
        ({"max_pages": 1}, "pdf_page_budget_exceeded"),
        # "First" + blank line + "Third" is 12 characters.
        ({"max_chars": 11}, "pdf_text_budget_exceeded"),
    ],
)
def test_extract_pdf_pages_text_enforces_page_and_text_budgets(
    tmp_path, limits: dict[str, int], reason: str
) -> None:
    pdf_path = _make_multipage_pdf(tmp_path, ["First", "Third"])

    assert extract_pdf_pages_text(pdf_path, max_pages=2, max_chars=12)
    with pytest.raises(PdfTextError, match=reason):
        extract_pdf_pages_text(pdf_path, **limits)


def test_extract_pdf_text_kills_timed_out_subprocess(tmp_path, monkeypatch) -> None:
    # A real child that would outlive the limit: run() returns only once it is dead.
    started = tmp_path / "started"
    slow_child = tmp_path / "slow_child.py"
    slow_child.write_text(
        "import pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).touch()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pdf_text, "__file__", str(slow_child))

    begin = time.monotonic()
    with pytest.raises(PdfTextError, match="pdf_timeout"):
        extract_pdf_text(started, timeout_seconds=5)

    assert started.exists()
    assert time.monotonic() - begin < 30


def test_extract_pdf_text_reads_last_stderr_line_and_rejects_control_chars(
    tmp_path, monkeypatch
) -> None:
    pdf_path = _make_multipage_pdf(tmp_path, ["Hello"])

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout=b"",
            stderr=b"WARNING: pypdf noise\npdf_encrypted\n",
        ),
    )
    with pytest.raises(PdfTextError, match="pdf_encrypted"):
        extract_pdf_text(pdf_path)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=b"hello\x00world",
            stderr=b"",
        ),
    )
    with pytest.raises(PdfTextError, match="pdf_binary_control_chars"):
        extract_pdf_text(pdf_path)


def test_overlong_single_line_splits_by_whitespace_as_original_substrings() -> None:
    parts = [
        f"tok-{i}" + ("  " if i % 3 == 0 else ("\t" if i % 5 == 0 else " "))
        for i in range(1100)
    ]
    line = "".join(parts).strip()

    chunks = chunk_text_with_metadata(line)

    assert [len(chunk.content.split()) for chunk in chunks] == [512, 512, 76]
    assert all(
        chunk.paragraph_start == 1 and chunk.paragraph_end == 1 for chunk in chunks
    )
    cursor = 0
    for chunk in chunks:
        pos = line.find(chunk.content, cursor)
        assert pos != -1
        # Only whitespace separates consecutive pieces in the original line.
        assert line[cursor:pos].strip() == ""
        cursor = pos + len(chunk.content)
    assert line[cursor:].strip() == ""
    assert [word for chunk in chunks for word in chunk.content.split()] == line.split()


def test_overlong_paragraph_packs_lines_before_splitting_long_line() -> None:
    short_lines = [f"| 客户{i:03d} | 华东 | {100 + i} |" for i in range(40)]
    long_line = " ".join(f"w{i}" for i in range(520))
    tail_line = "| 合计 | 全国 | 9999 |"
    paragraph = "\n".join([*short_lines, long_line, tail_line])

    groups = paragraph_groups(paragraph)
    assert groups == [ChunkText(paragraph, 1, 1)]

    chunks = split_paragraph_groups(groups)
    assert all(len(chunk.content.split()) <= 512 for chunk in chunks)
    assert all(
        chunk.paragraph_start == 1 and chunk.paragraph_end == 1 for chunk in chunks
    )
    # Short lines stay packed with their original newlines.
    assert "\n".join(short_lines[:5]) in chunks[0].content
    assert [
        word for chunk in chunks for word in chunk.content.split()
    ] == paragraph.split()


def _legacy_chunk_text_with_metadata(
    content: str, max_tokens: int = 512
) -> list[ChunkText]:
    paragraphs = split_paragraphs(content)
    chunks: list[ChunkText] = []
    buffer: list[str] = []
    buffer_start = 0
    token_count = 0

    for paragraph_index, paragraph in enumerate(paragraphs, start=1):
        words = paragraph.split()
        word_count = len(words)

        if word_count > max_tokens:
            if buffer:
                chunks.append(
                    ChunkText("\n\n".join(buffer), buffer_start, paragraph_index - 1)
                )
                buffer = []
                token_count = 0
            for start in range(0, len(words), max_tokens):
                chunks.append(
                    ChunkText(
                        " ".join(words[start : start + max_tokens]),
                        paragraph_index,
                        paragraph_index,
                    )
                )
            continue

        if token_count + word_count > max_tokens and buffer:
            chunks.append(
                ChunkText("\n\n".join(buffer), buffer_start, paragraph_index - 1)
            )
            buffer = []
            token_count = 0

        if not buffer:
            buffer_start = paragraph_index
        buffer.append(paragraph)
        token_count += word_count

    if buffer:
        chunks.append(ChunkText("\n\n".join(buffer), buffer_start, len(paragraphs)))

    return chunks


def _run_legacy_and_new_pipeline(
    content: str, document_name: str
) -> tuple[
    tuple[str, list[ChunkText], list[ChunkText], list[ChunkText]],
    tuple[str, list[ChunkText], list[ChunkText], list[ChunkText]],
]:
    legacy_cleaned = [
        ChunkText(cleaned, r.paragraph_start, r.paragraph_end, r.page_number)
        for r in _legacy_chunk_text_with_metadata(content)
        if (cleaned := strip_invisible_chars(r.content).strip())
    ]
    legacy_full_text = "\n\n".join(r.content for r in legacy_cleaned)
    legacy_pages = [
        r.page_number for r in legacy_cleaned for _ in split_paragraphs(r.content)
    ]
    legacy_passages = (
        chunk_text_with_passages(
            legacy_full_text, document_name=document_name, pages=legacy_pages
        )
        or legacy_cleaned
    )
    legacy_sliding = chunk_text_for_strategy(
        legacy_full_text, SLIDING_WINDOW_CHUNK_STRATEGY
    )

    new_groups = [
        ChunkText(cleaned, g.paragraph_start, g.paragraph_end, g.page_number)
        for g in paragraph_groups(content)
        if (cleaned := strip_invisible_chars(g.content).strip())
    ]
    new_full_text = "\n\n".join(g.content for g in new_groups)
    new_pages = [g.page_number for g in new_groups for _ in split_paragraphs(g.content)]
    new_paragraphs = split_paragraph_groups(new_groups)
    new_passages = (
        chunk_text_with_passages(
            new_full_text, document_name=document_name, pages=new_pages
        )
        or new_paragraphs
    )
    new_sliding = chunk_text_for_strategy(new_full_text, SLIDING_WINDOW_CHUNK_STRATEGY)

    return (
        (legacy_full_text, legacy_cleaned, legacy_passages, legacy_sliding),
        (new_full_text, new_paragraphs, new_passages, new_sliding),
    )


def test_no_overlong_paragraph_matches_legacy_full_text_and_chunks_byte_for_byte() -> (
    None
):
    repo_root = Path(__file__).resolve().parents[4]
    corpus_dir = repo_root / "data" / "business_knowledge_base"
    corpus_files = sorted(corpus_dir.rglob("*.md"))
    assert len(corpus_files) >= 150

    for path in corpus_files:
        text = path.read_text(encoding="utf-8-sig")
        assert all(len(p.split()) <= 512 for p in split_paragraphs(text))
        legacy, current = _run_legacy_and_new_pipeline(text, path.stem)
        assert current == legacy, f"mismatch on corpus file {path.name}"

    rng = random.Random(20261230)
    tokens = [
        "华东区",
        "销售额",
        "123.45",
        "CUST-0001",
        "\u200b",
        "\u3164",
        "\ufeff",
        "\t",
        "   ",
        "|",
        "# 标题",
        "## 小节",
    ]
    separators = ["\n\n", "\n \n", "\n\t\n", "\r\n", "\r\n\r\n", "\n", " ", "\t"]

    for case_index in range(500):
        piece_count = rng.randint(1, 35)
        parts: list[str] = []
        for _ in range(piece_count):
            parts.append(rng.choice(tokens))
            parts.append(rng.choice(separators))
        sample = "".join(parts)
        if any(len(p.split()) > 512 for p in split_paragraphs(sample)):
            continue
        legacy, current = _run_legacy_and_new_pipeline(sample, f"rand-{case_index}")
        assert current == legacy, f"mismatch on random case {case_index}"


def _wide_table(columns: list[str], row_count: int = 84) -> tuple[str, list[list[str]]]:
    rows = [
        [f"CUST-{r:04d}", *(str(1000000 + r * 100 + c) for c in range(1, len(columns)))]
        for r in range(1, row_count + 1)
    ]
    lines = [columns, ["---"] * len(columns), *rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines), rows


@pytest.mark.parametrize("column_count", [8, 12, 20])
def test_overlong_wide_table_keeps_each_value_with_its_column_and_row(
    column_count: int,
) -> None:
    columns = ["客户编号", *(f"销售额列{c:02d}" for c in range(1, column_count))]
    table, rows = _wide_table(columns)
    assert len(table.split()) > 512

    passages = chunk_text_with_passages(table, document_name="客户表")

    bodies = [passage.content.split("\n", 1)[1] for passage in passages]
    assert len(passages) <= 3 * len(rows)
    assert all(len(body) <= 160 for body in bodies)
    lines = [line for body in bodies for line in body.split("\n")]
    for row in rows:
        own = [line for line in lines if line.startswith(f"客户编号：{row[0]}")]
        pairs = {pair for line in own for pair in line.split("；")}
        assert pairs == {f"{name}：{cell}" for name, cell in zip(columns, row)}


def test_overlong_table_loses_no_text_in_odd_rows() -> None:
    columns = [
        "编号",
        *(f"二〇二五年度华东区域企业客户净销售额第{c}季度" for c in range(1, 9)),
    ]
    table, _ = _wide_table(columns)
    lines = table.split("\n")
    note = "说明" * 150
    # No separator line: the second line is data.  Then an escaped pipe, an
    # empty cell, a cell longer than a passage, an extra cell, a line of prose.
    odd = [
        lines[0],
        "| FIRST-ROW | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 |",
        *lines[2:],
        r"| ODD-1 | a\|b |  | 3 | 4 | 5 | 6 | 7 | 8 | 多出的一格 |",
        f"| ODD-2 | {note} | 2 |",
        "合计以财务确认为准",
    ]

    passages = chunk_text_with_passages("\n".join(odd), document_name="表")

    text = "\n".join(passage.content.split("\n", 1)[1] for passage in passages)
    assert "编号：FIRST-ROW" in text
    assert r"a\|b" in text and "多出的一格" in text and "合计以财务确认为准" in text
    assert "：（空）" in text
    assert text.count("说明") == 150
    assert "第1季度：1" in text and "第8季度：8" in text
    assert all(len(p.content.split("\n", 1)[1]) <= 160 for p in passages)


def test_only_overlong_tables_are_rewritten(monkeypatch) -> None:
    """Shorter paragraphs keep the passages their citations already point at."""

    def refuse(*_args: object) -> list[str]:
        raise AssertionError("a paragraph within 512 words must not be rewritten")

    monkeypatch.setattr("app.utils.document_chunk._labelled_rows", refuse)
    monkeypatch.setattr("app.utils.document_chunk._split_overlong_parts", refuse)
    columns = ["客户编号", *(f"销售额列{c:02d}" for c in range(1, 12))]
    small, _ = _wide_table(columns, row_count=5)
    assert len(small.split()) <= 512
    chunk_text_with_passages(small)
    corpus = Path(__file__).resolve().parents[4] / "data" / "business_knowledge_base"
    for path in corpus.rglob("*.md"):
        chunk_text_with_passages(path.read_text(encoding="utf-8-sig"))
    big, _ = _wide_table(columns)
    with pytest.raises(AssertionError, match="must not be rewritten"):
        chunk_text_with_passages(big)


@pytest.mark.parametrize("prefix", ["---", "> 口径：含税", "单位：万元"])
@pytest.mark.parametrize("column_count", [6, 12])
def test_overlong_table_after_prefix_keeps_every_row_and_column(
    prefix: str,
    column_count: int,
) -> None:
    columns = ["客户编号", *(f"销售额列{c:02d}" for c in range(1, column_count))]
    table, rows = _wide_table(columns)
    table_lines = table.split("\n")
    overlong_paragraph = f"{prefix}\n{table}"
    assert len(overlong_paragraph.split()) > 512
    doc = f"# 销售报告\n\n以下为本季度明细。\n\n{overlong_paragraph}"

    passages = chunk_text_with_passages(doc)

    bodies = [passage.content.split("\n", 1)[1] for passage in passages]
    assert all(len(body) <= 160 for body in bodies)
    if column_count == 6:
        header = "\n".join(table_lines[:2])
        table_bodies = [body for body in bodies if "CUST-" in body]
        assert table_bodies
        assert all(body.startswith(f"{header}\n") for body in table_bodies)
        packed_rows = [
            line
            for body in table_bodies
            for line in body[len(header) + 1 :].split("\n")
        ]
        assert packed_rows == table_lines[2:]
    else:
        lines = [line for body in bodies for line in body.split("\n")]
        for row in rows:
            own = [line for line in lines if line.startswith(f"客户编号：{row[0]}")]
            pairs = {pair for line in own for pair in line.split("；")}
            assert pairs == {f"{name}：{cell}" for name, cell in zip(columns, row)}


def _named_table(
    columns: list[str], row_prefix: str, row_count: int, base: int
) -> tuple[str, list[list[str]]]:
    rows = [
        [
            f"{row_prefix}-{r:04d}",
            *(str(base + r * 100 + c) for c in range(1, len(columns))),
        ]
        for r in range(1, row_count + 1)
    ]
    lines = [columns, ["---"] * len(columns), *rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines), rows


@pytest.mark.parametrize("column_count", [6, 12])
def test_two_tables_in_one_overlong_paragraph_keep_their_own_headers(
    column_count: int,
) -> None:
    sales_cols = ["客户编号", *(f"销售额列{c:02d}" for c in range(1, column_count))]
    cost_cols = ["客户编号", *(f"成本列{c:02d}" for c in range(1, column_count))]
    sales_table, sales_rows = _named_table(sales_cols, "SALE", 45, 1_000_000)
    cost_table, cost_rows = _named_table(cost_cols, "COST", 45, 2_000_000)
    paragraph = f"{sales_table}\n## 成本\n{cost_table}"
    assert "\n\n" not in paragraph
    assert len(paragraph.split()) > 512

    passages = chunk_text_with_passages(paragraph, document_name="经营表")

    bodies = [passage.content.split("\n", 1)[1] for passage in passages]
    assert all(len(body) <= 160 for body in bodies)
    if column_count == 6:
        sales_header = "\n".join(sales_table.split("\n")[:2])
        cost_header = "\n".join(cost_table.split("\n")[:2])
        sales_bodies = [body for body in bodies if "SALE-" in body]
        cost_bodies = [body for body in bodies if "COST-" in body]
        assert sales_bodies and cost_bodies
        assert all(
            body.startswith(f"{sales_header}\n") and "成本列" not in body
            for body in sales_bodies
        )
        assert all(
            body.startswith(f"{cost_header}\n") and "销售额列" not in body
            for body in cost_bodies
        )
        assert [
            line
            for body in sales_bodies
            for line in body[len(sales_header) + 1 :].split("\n")
        ] == sales_table.split("\n")[2:]
        assert [
            line
            for body in cost_bodies
            for line in body[len(cost_header) + 1 :].split("\n")
        ] == cost_table.split("\n")[2:]
    else:
        lines = [line for body in bodies for line in body.split("\n")]
        assert all("销售额列01：成本列01" not in line for line in lines)
        for row in sales_rows:
            own = [line for line in lines if line.startswith(f"客户编号：{row[0]}")]
            pairs = {pair for line in own for pair in line.split("；")}
            assert pairs == {f"{name}：{cell}" for name, cell in zip(sales_cols, row)}
        for row in cost_rows:
            own = [line for line in lines if line.startswith(f"客户编号：{row[0]}")]
            pairs = {pair for line in own for pair in line.split("；")}
            assert pairs == {f"{name}：{cell}" for name, cell in zip(cost_cols, row)}


def test_overlong_blockquote_is_indexed_while_short_quotes_stay_skipped() -> None:
    overlong_quote = "\n".join(
        f"> 条款 Q-{i:03d}：客户回款与对账核查细则说明 alpha beta gamma delta"
        for i in range(1, 101)
    )
    assert len(overlong_quote.split()) > 512
    doc = f"# 合规手册\n\n> 文档编号：DOC-0001\n\n---\n\n正文导言。\n\n{overlong_quote}"

    passages = chunk_text_with_passages(doc)

    bodies = [passage.content.split("\n", 1)[1] for passage in passages]
    joined = "\n".join(bodies)
    assert "文档编号" not in joined
    assert all(f"Q-{i:03d}" in joined for i in range(1, 101))
    assert all(len(body) <= 160 for body in bodies)


def test_duplicate_truncated_column_names_get_bounded_column_numbers() -> None:
    quarter_cols = [
        f"二〇二五年度华东区域第{q}季度企业客户含税净销售额合计"
        for q in ("一", "二", "三", "四")
    ]
    assert len({f"{c[:11]}…{c[-12:]}" for c in quarter_cols}) == 1
    columns = [
        "客户编号",
        *quarter_cols,
        *(f"补充指标列{c:02d}" for c in range(1, 6)),
    ]
    table, rows = _wide_table(columns)
    assert len(table.split()) > 512

    passages = chunk_text_with_passages(table, document_name="季度表")

    bodies = [passage.content.split("\n", 1)[1] for passage in passages]
    assert all(len(body) <= 160 for body in bodies)
    lines = [line for body in bodies for line in body.split("\n")]
    first_row = rows[0]
    first_pairs = [
        pair
        for line in lines
        if line.startswith(f"客户编号：{first_row[0]}")
        for pair in line.split("；")
    ]
    name_by_value = {
        val: col_name for col_name, val in (pair.split("：", 1) for pair in first_pairs)
    }
    rendered_names = [name_by_value[val] for val in first_row]
    assert len(set(rendered_names)) == len(columns)
    assert all(len(name) <= MAX_PASSAGE_COLUMN_CHARS for name in rendered_names)
    for col_number, rendered in enumerate(rendered_names[1:5], start=2):
        assert f"（第{col_number}列）" in rendered
    assert rendered_names[0] == "客户编号"
    assert rendered_names[5:] == [f"补充指标列{c:02d}" for c in range(1, 6)]
    for row in rows:
        own = [line for line in lines if line.startswith(f"客户编号：{row[0]}")]
        pairs = {pair for line in own for pair in line.split("；")}
        assert pairs == {f"{name}：{cell}" for name, cell in zip(rendered_names, row)}


def _passage_bodies(paragraph: str) -> list[str]:
    assert "\n\n" not in paragraph and len(paragraph.split()) > 512
    passages = chunk_text_with_passages(paragraph, document_name="经营表")
    bodies = [passage.content.split("\n", 1)[1] for passage in passages]
    assert all(len(body) <= 160 for body in bodies)
    return bodies


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _assert_rows_use_columns(
    paragraph: str, columns: list[str], rows: list[list[str]]
) -> None:
    """Every row is found under exactly these column names, narrow table or wide."""
    bodies = _passage_bodies(paragraph)
    lines = [line for body in bodies for line in body.split("\n")]
    for row in rows:
        holders = [body for body in bodies if _row(row) in body.split("\n")]
        if holders:
            assert all(body.startswith(f"{_row(columns)}\n") for body in holders), row
            continue
        own = [line for line in lines if line.startswith(f"{columns[0]}：{row[0]}")]
        pairs = {pair for line in own for pair in line.split("；")}
        assert pairs == {f"{name}：{cell}" for name, cell in zip(columns, row)}


@pytest.mark.parametrize("column_count", [6, 12])
def test_tables_directly_below_each_other_keep_their_own_headers(
    column_count: int,
) -> None:
    tables = []
    for label, prefix, base in (
        ("销售额", "SALE", 1_000_000),
        ("成本", "COST", 2_000_000),
        ("2025年", "PLAN", 3_000_000),
    ):
        columns = ["客户编号", *(f"{label}列{c:02d}" for c in range(1, column_count))]
        tables.append((columns, *_named_table(columns, prefix, 45, base)))
    paragraph = "\n".join(table for _, table, _ in tables)

    for columns, _, rows in tables:
        _assert_rows_use_columns(paragraph, columns, rows)


@pytest.mark.parametrize("column_count", [6, 12])
@pytest.mark.parametrize("unit", ["", "万元"])
def test_separator_above_a_total_does_not_start_a_table(
    column_count: int, unit: str
) -> None:
    columns = ["客户编号", *(f"销售额列{c:02d}" for c in range(1, column_count))]
    table, plain_rows = _wide_table(columns)
    separator = table.split("\n")[1]
    rows = [[row[0], *(f"{cell}{unit}" for cell in row[1:])] for row in plain_rows]
    total = ["合计", *(f"{998877 + c}{unit}" for c in range(1, column_count))]
    lines = [_row(columns), separator, *map(_row, rows), separator, _row(total)]

    _assert_rows_use_columns("\n".join(lines), columns, [*rows, total])


@pytest.mark.parametrize("column_count", [6, 12])
@pytest.mark.parametrize(
    "above",
    [
        ["二〇二五年销售表", "单位：万元"],
        ["二〇二五年销售表", "单位：万元", "口径：含税"],
        [f"{mark}：{'详细口径' * 14}{mark}" for mark in ("说明一", "说明二", "说明三")],
    ],
)
def test_title_rows_above_an_overlong_table_stay_searchable(
    column_count: int, above: list[str]
) -> None:
    columns = ["客户编号", *(f"销售额列{c:02d}" for c in range(1, column_count))]
    table, rows = _wide_table(columns)
    paragraph = "\n".join([*(f"| {text} | |" for text in above), table])

    text = "\n".join(_passage_bodies(paragraph))

    assert all(title in text for title in above)
    _assert_rows_use_columns(paragraph, columns, rows)


@pytest.mark.parametrize("column_count", [2, 6, 12])
@pytest.mark.parametrize(
    "header_only",
    [["合计", "998877"], ["客户编号", "退货额"], ["本期无退货记录", ""]],
)
@pytest.mark.parametrize("between", ["", "以下为销售明细"])
def test_table_with_only_a_header_is_kept_and_not_lent_to_the_next_table(
    column_count: int, header_only: list[str], between: str
) -> None:
    columns = ["客户编号", *(f"销售额列{c:02d}" for c in range(1, column_count))]
    table, rows = _wide_table(columns, row_count=200)
    first = f"{_row(header_only)}\n| --- | --- |"
    paragraph = "\n".join(part for part in (first, between, table) if part)

    text = "\n".join(_passage_bodies(paragraph))

    assert all(cell in text for cell in header_only)
    _assert_rows_use_columns(paragraph, columns, rows)


def test_rows_divided_by_separators_stay_in_their_table() -> None:
    columns = ["客户", "状态", "说明"]
    rows = [
        [f"{first}{second}公司", "正常", "按期回款"]
        for first in "甲乙丙丁戊己庚辛壬癸"
        for second in "东南西北中上下左右前"
    ]
    separator = _row(["---"] * 3)
    lines = [_row(columns), separator]
    for row in rows:
        lines += [_row(row), separator]

    _assert_rows_use_columns("\n".join(lines), columns, rows)


@pytest.mark.parametrize(
    "content",
    [
        "|" + "长" * 40_000 + "|b|\n|---|---|\n" + "\n".join(["|甲|1|"] * 60),
        "\n\n".join(
            f"# 第{part}篇\n\n|{'长' * 40_000}|\n|---|\n|{'字' * 50}|"
            for part in range(6)
        ),
        "# AB-" + "1" * 200_000 + "\n\n" + "\n\n".join(["正文" * 80] * 60),
    ],
    ids=["one_table", "many_sections", "label"],
)
def test_passages_that_repeat_too_much_are_refused(content: str) -> None:
    with pytest.raises(DocumentTooLargeError):
        chunk_text_with_passages(content)


def test_long_text_that_repeats_little_keeps_every_character() -> None:
    row = "字" * 1_000_000
    pieces = chunk_text_with_passages(row)
    assert "".join(piece.content for piece in pieces) == row

    table = f"|{'长' * 160}|\n|---|\n|{'字' * 20_000}|"
    body = "".join(piece.content[-1] for piece in chunk_text_with_passages(table))
    assert body == f"|{'字' * 20_000}|"


@pytest.mark.parametrize(
    "content",
    [
        "A" * 400_000,
        f"|{'长' * 250_000}|b|\n|---|---|\n" + "|---|---|\n| 甲 | 乙 |\n" * 12_000,
        "|" + "列|" * 100_000 + "\n|---|---|\n" + "|---|---|\n| 甲 |\n" * 12_000,
    ],
    ids=["capitals", "long_name", "many_columns"],
)
def test_long_text_is_cut_in_linear_time(content: str) -> None:
    started = time.monotonic()
    assert chunk_text_with_passages(content)
    assert time.monotonic() - started < 20


def test_passages_are_limited_in_number_across_sections(monkeypatch) -> None:
    content = "\n\n".join(f"# {part}\n\n甲" for part in range(50))
    monkeypatch.setattr("app.utils.document_chunk.MAX_PASSAGES", 50)
    assert len(chunk_text_with_passages(content)) == 50
    with pytest.raises(DocumentTooLargeError):
        chunk_text_with_passages(content + "\n\n# 末\n\n乙")


def test_long_list_of_short_sections_is_still_accepted() -> None:
    content = "## 编号\n\n说明一二三四五六七八\n\n" * 340_000
    assert len(chunk_text_with_passages(content)) == 340_000


def test_passage_limit_grows_with_the_text_up_to_a_ceiling() -> None:
    assert [passage_char_limit(size) for size in (0, 2_000_000, 20_000_000)] == [
        10_000_000,
        16_000_000,
        50_000_000,
    ]
