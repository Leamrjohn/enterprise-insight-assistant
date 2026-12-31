"""RAG R7: a saved web page, as untrusted input, becomes Markdown."""

import json
import sys
import time
from pathlib import Path

import pytest
from app.core.exceptions import DocumentTooLargeError
from app.modules.documents.ingestion import build_chunks
from app.utils import document_chunk, html_blocks
from app.utils.child_process import (
    ChildOutputError,
    ChildTimeoutError,
    run_isolated,
)
from app.utils.document_blocks import parse_markdown
from app.utils.document_chunk import (
    PASSAGE_V2_CHUNK_STRATEGY,
    file_paragraph_groups,
)
from app.utils.html_blocks import (
    MAX_TABLE_CELLS,
    SAME_AS_ABOVE,
    HtmlTextError,
    extract_html_text,
    html_to_markdown,
)

FORMATS = Path(__file__).resolve().parents[2] / "fixtures" / "evaluation_rag_formats"


def _expected(sample: str) -> dict:
    path = FORMATS / "expected" / f"{sample}.expected.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _refused(tmp_path: Path, page: str | bytes, **kwargs) -> str:
    path = tmp_path / "page.html"
    path.write_bytes(page if isinstance(page, bytes) else page.encode())
    with pytest.raises(HtmlTextError) as error:
        extract_html_text(path, **kwargs)
    return error.value.reason


@pytest.mark.parametrize(
    "sample", ["H1_news_article", "H2_spec_comparison", "H3_gbk_notice"]
)
def test_samples_match_the_expected_answers(sample: str) -> None:
    expected = _expected(sample)
    text = extract_html_text(FORMATS / "samples" / f"{sample}.html")
    blocks = parse_markdown(text)

    paths: list[list[str]] = []
    path: list[str] = []
    for block in blocks:
        if block.kind == "heading":
            path = [*path[: block.level - 1], block.text]
            paths.append(path)
    assert paths == expected["heading_paths"]

    tables = [index for index, block in enumerate(blocks) if block.kind == "table"]
    assert len(tables) == len(expected["tables"])
    for index, answer in zip(tables, expected["tables"]):
        assert blocks[index - 1].text == answer["caption"]
        columns, *rows = blocks[index].rows
        assert list(columns) == answer["columns"]
        for cell in answer["cells"]:
            row = next(row for row in rows if cell["row_key"] in row)
            assert row[columns.index(cell["column"])] == cell["value"], cell

    for snippet in expected["required_text_snippets"]:
        assert snippet in text
    for snippet in expected["forbidden_text_snippets"]:
        assert snippet not in text


def test_every_table_chunk_of_a_page_names_its_table_and_columns() -> None:
    path = FORMATS / "samples" / "H2_spec_comparison.html"
    answers = _expected("H2_spec_comparison")["tables"]
    _, chunks = build_chunks(
        file_paragraph_groups(path),
        document_name="选型",
        file_type=".html",
        count=len,
    )
    tables = [c for c in chunks[PASSAGE_V2_CHUNK_STRATEGY] if c.tables]
    assert len(tables) > 2
    for chunk in tables:
        answer = answers[chunk.tables[0].table - 1]
        assert answer["caption"] in chunk.content
        assert any(column in chunk.content for column in answer["columns"][1:])


@pytest.mark.parametrize(
    "hidden",
    [
        "<div hidden>",
        "<div HIDDEN='until-found'>",
        "<div hidden/>",
        "<div aria-hidden='true'>",
        "<div style='display: none'>",
        "<div style='color:red; DISPLAY :\n NONE !important'>",
        "<div style='visibility: hidden'>",
        # The browser keeps the first of two attributes.
        "<div style='display:none' style=''>",
        *(f"<{tag}>" for tag in ("nav", "header", "footer", "aside")),
        *(f"<{tag}>" for tag in ("button", "noscript", "template", "svg")),
    ],
)
def test_hidden_text_is_left_out_and_the_text_after_it_is_kept(hidden: str) -> None:
    tag = hidden.strip("</>").split()[0].rstrip("/")
    page = (
        f"<p>前文</p>{hidden}密令<img src=x><br><input value=密令>"
        f"<p hidden>密令<table><tr><td>密令</table></{tag}><p>后文</p>"
    )
    assert html_to_markdown(page) == "前文\n\n后文"


@pytest.mark.parametrize(
    "page",
    [
        "<form><h1>制度</h1><p>正文</form><p>页脚横幅",
        "<form><main><h1>制度</h1><p>正文</main></form><p>页脚横幅",
        "<p>前文<main><p>前文</p><form>正文</form></main>",
        "<article><p>前文</p><form><table><tr><td>正文</table></form></article>",
        "<form id=aspnetForm><input type=hidden value=x><div><p>正文</div></form>",
        "<p>前文<form><p>正文",
    ],
    ids=["heading", "main", "in_main", "in_article", "whole_page", "unclosed"],
)
def test_a_page_with_its_own_text_in_a_form_is_refused(tmp_path, page: str) -> None:
    assert _refused(tmp_path, page) == "html_form_text"


@pytest.mark.parametrize(
    "form",
    [
        "<form><label>搜索 <input value=密令></label><button>查找</button></form>",
        "<form><fieldset><legend>部门</legend><select><option>密令</select></form>",
        "<form><p hidden>密令</p><textarea>密令</textarea><script>密令</script></form>",
        "<footer><form><p>密令</p></form></footer>",
    ],
    ids=["search", "select", "hidden", "in_footer"],
)
def test_a_form_that_only_asks_is_left_out(form: str) -> None:
    assert html_to_markdown(f"<p>前文</p>{form}<p>后文") == "前文\n\n后文"


def test_a_form_beside_the_main_part_does_not_matter() -> None:
    form = "<form><p>订阅我们的邮件</form>"
    assert html_to_markdown(f"{form}<main><p>正文</main>{form}") == "正文"
    assert html_to_markdown(f"{form}<article><p>正文</article>") == "正文"


def test_scripts_comments_and_links_leave_nothing() -> None:
    page = (
        "<!-- 密令 --><style>.a{content:'密令'}</style><script>var a='<p>密令</p>'"
        "</script><p>见<a href='javascript:alert(1)' title=密令>制度</a>"
        "<img src='http://example.invalid/x.png' alt=密令>。</p>"
        "<iframe src='http://example.invalid'>密令</iframe>&lt;b&gt;"
    )
    assert html_to_markdown(page) == "见制度。\n\n<b>"


def test_void_elements_do_not_wait_for_an_end_tag() -> None:
    page = "".join(f"<div hidden><{tag}></div>" for tag in sorted(html_blocks._VOID))
    assert html_to_markdown(f"{page}<p>正文</p>") == "正文"


def test_only_the_main_part_or_the_single_article_is_kept() -> None:
    assert html_to_markdown("<p>栏目</p><main><p>正文</p></main>") == "正文"
    assert html_to_markdown("<p>栏目</p><article><p>正文</p></article>") == "正文"
    two = "<article><p>甲</p></article><article><p>乙</p></article>"
    assert html_to_markdown(f"<p>列表</p>{two}") == "列表\n\n甲\n\n乙"
    # An empty or hidden <main> must not hide the page.
    assert html_to_markdown("<main hidden>x</main><main></main><p>正文") == "正文"


def test_title_stands_in_for_a_missing_h1_but_is_no_text_of_its_own(tmp_path) -> None:
    head = "<head><title> 差旅\n制度 </title></head>"
    assert html_to_markdown(f"{head}<p>正文") == "# 差旅 制度\n\n正文"
    assert html_to_markdown(f"{head}<h1>报销</h1><p>正文") == "# 报销\n\n正文"
    article = "<article><header><h1>报销</h1><p>作者</p></header><p>正文</article>"
    assert html_to_markdown(head + article) == "# 报销\n\n正文"
    assert _refused(tmp_path, f"{head}<script>render()</script>") == "html_no_text"


def test_unclosed_and_crossed_tags_lose_nothing() -> None:
    assert html_to_markdown("<p hidden>密令<p>甲<ul><li>乙<li>丙</ul>丁") == (
        "甲\n\n- 乙\n- 丙\n\n丁"
    )
    assert html_to_markdown("<div><b><p>甲</b>乙</p></div><p>丙") == "甲乙\n\n丙"
    assert html_to_markdown("<h2>标题<p>甲<p>乙") == "## 标题\n\n甲\n\n乙"
    assert html_to_markdown("<h2>标题</h3>甲") == "## 标题\n\n甲"
    assert html_to_markdown("<table><td>甲<td>乙<tr><td>丙</div><td>丁") == (
        "| 甲 | 乙 |\n|---|---|\n| 丙 | 丁 |"
    )


def test_lists_code_and_line_breaks() -> None:
    page = (
        "<ol start=3><li>甲<ul><li>乙</ul><li><p>丙<p>丁</ol>"
        "<ul><li><h3>小节</h3><p>说明</ul><pre>a  = 1\n\n# b</pre>第一行\n  续行<br>a\nb"
    )
    assert html_to_markdown(page) == (
        "3. 甲\n  - 乙\n4. 丙\n   丁\n\n### 小节\n\n说明\n\n"
        "```\na  = 1\n\n# b\n```\n\n第一行续行\na b"
    )


def test_page_text_cannot_pose_as_a_heading_quote_or_code() -> None:
    page = "<h1>制度</h1><p># 冒充标题<p>&gt; 500 元需审批<p>```<p>正文"
    blocks = parse_markdown(html_to_markdown(page))
    assert [block.kind for block in blocks] == ["heading"] + ["paragraph"] * 4
    assert blocks[2].text == "\\> 500 元需审批"


def _rows(table: str) -> tuple[tuple[str, ...], ...]:
    (block,) = parse_markdown(html_to_markdown(table))
    assert block.kind == "table"
    return block.rows


def test_merged_cells_are_filled_in() -> None:
    long = "长" * 201
    rows = _rows(
        "<table><tr><th>类<th>值<th>备注"
        f"<tr><td rowspan=2>甲<td>1<td rowspan=0>{long}<tr><td>2<tr><td>乙<td>a|b"
        "<tr><td colspan=9>合计</table>"
    )
    assert rows == (
        ("类", "值", "备注"),
        ("甲", "1", long),
        ("甲", "2", SAME_AS_ABOVE),
        ("乙", "a\\|b", SAME_AS_ABOVE),
        ("合计", "合计", "合计"),
    )


def test_a_rowspan_ends_with_its_row_group() -> None:
    rows = _rows(
        "<table><thead><tr><th rowspan=5>类<th>值<tbody><tr><td>甲<td>1</table>"
    )
    assert rows == (("类", "值"), ("甲", "1"))


def test_column_names_come_from_th_or_the_first_row_but_not_from_row_heads() -> None:
    assert _rows("<table><tr><td>类<td>值<tr><td>甲<td>1</table>")[0] == ("类", "值")
    assert _rows("<table><tr><th>姓名<td>张三<tr><th>工号<td>7</table>") == (
        ("", ""),
        ("姓名", "张三"),
        ("工号", "7"),
    )


@pytest.mark.parametrize(
    "table",
    [
        "<table><tr><td>甲<tr><td>乙</table>",
        "<table><tr><td><h3>甲</h3><td>乙</table>",
        "<table><tr><td>甲<td><table><tr><td>乙</table></table>",
    ],
)
def test_tables_that_only_arrange_the_page_are_read_as_text(table: str) -> None:
    text = html_to_markdown(table)
    assert "|" not in text
    assert [part.lstrip("# ") for part in text.split("\n\n")] == ["甲", "乙"]


def _table(rows: int, columns: int) -> str:
    return "<table>" + ("<tr>" + "<td>1" * columns) * rows + "</table>"


# 19 000 cells once filled in: one such table is allowed, two are not.
_MERGED_TABLE = (
    "<table><tr><td colspan=99 rowspan=190>1<td>1" + "<tr><td>1" * 189 + "</table>"
)


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        ("<table><tr><td colspan=100000>甲<td>乙</table>", "table"),
        (_MERGED_TABLE * 300, "table"),
        (
            f"<table><tr><td rowspan=20000>{'长' * 50_000}<td>1"
            + "<tr><td>1" * 19_999
            + "</table>",
            "table",
        ),
        ("<div>" * 10_000 + "正文" + "</div>" * 10_000, "nesting"),
        ("<b>" * 1_000_000 + "正文", "nesting"),
        ("<table><tr><td>" * 10_000, "nesting"),
        ("<p>" + "长" * 4_000_000 + "a" * 6_000_001, "text"),
        ("<title>" + "a" * 10_000_001 + "</title><p>正文", "text"),
        ("<pre>" + "`" * 5_000_000, "text"),
        # Every line of a deep item repeats its indent.
        ("<ul><li>" * 480 + "a<br>" * 100_000, "text"),
        (b"<p>" + b"a" * html_blocks.MAX_FILE_BYTES, "file"),
    ],
    ids=[
        "colspan",
        "many_tables",
        "rowspan",
        "nesting",
        "unclosed",
        "nested_tables",
        "text",
        "title",
        "code_fence",
        "deep_list",
        "file",
    ],
)
def test_oversized_pages_are_refused_quickly(tmp_path, page, reason: str) -> None:
    started = time.monotonic()
    assert _refused(tmp_path, page) == f"html_{reason}_budget_exceeded"
    assert time.monotonic() - started < 30


def test_the_marks_markdown_adds_count_too(monkeypatch) -> None:
    monkeypatch.setattr(html_blocks, "MAX_CHARS", 1000)
    assert len(html_to_markdown("<p>a" * 334)) == 1000
    with pytest.raises(HtmlTextError, match="html_text_budget_exceeded"):
        html_to_markdown("<p>a" * 335)


@pytest.mark.parametrize("file_type", [".HTML", ".md"])
def test_a_web_page_has_the_passage_limit_of_every_document(
    monkeypatch, file_type: str
) -> None:
    text = html_to_markdown(_table(50, 40))
    assert build_chunks([text], document_name="表", file_type=file_type)[1]
    monkeypatch.setattr(document_chunk, "MAX_PASSAGE_CHAR_LIMIT", 1000)
    with pytest.raises(DocumentTooLargeError):
        build_chunks([text], document_name="表", file_type=file_type)


def test_a_page_at_the_limits_is_read() -> None:
    assert html_to_markdown("<div>" * 900 + "正文") == "正文"
    # Its last column alone starts new cells, so the 98 copies are left out.
    assert _rows(_MERGED_TABLE)[1] == ("1",) * 100
    assert len(_rows(_table(MAX_TABLE_CELLS // 100, 100))) == MAX_TABLE_CELLS // 100
    # A rowspan reaches only rows that exist.
    assert _rows("<table><tr><td rowspan=20000>甲<td>乙</table>") == (("甲", "乙"),)


def test_encodings(tmp_path) -> None:
    path = tmp_path / "page.htm"
    for charset in ("gbk", "GB2312", "gb18030"):
        path.write_bytes(f"<meta charset={charset}><p>制度".encode("gb18030"))
        assert extract_html_text(path) == "制度"
    path.write_bytes("\ufeff<p>制度".encode())
    assert extract_html_text(path) == "制度"
    for page in (
        "<p>制度".encode("gbk"),
        "<meta charset=big5><p>制度".encode("big5"),
        "<meta charset=gbk><p>制度".encode("gbk") + b"\xff\xff",
        "<p>制度".encode("utf-16"),
        b"<p>" + b" " * 4096 + "<meta charset=gbk>制度".encode("gbk"),
    ):
        assert _refused(tmp_path, page) == "html_encoding_unsupported"


def test_binary_and_slow_pages_are_refused(tmp_path) -> None:
    assert _refused(tmp_path, b"<p>a\x01b") == "html_binary_control_chars"
    assert _refused(tmp_path, "<p>a", timeout_seconds=0.001) == "html_timeout"


@pytest.mark.skipif(sys.platform == "win32", reason="rlimit is POSIX only")
def test_memory_limit_ends_only_the_child(tmp_path, monkeypatch) -> None:
    script = tmp_path / "html_blocks.py"
    source = Path(html_blocks.__file__).read_text(encoding="utf-8")
    limit = "MAX_MEMORY_BYTES = 2 * 1024**3"
    assert limit in source
    script.write_text(source.replace(limit, "MAX_MEMORY_BYTES = 64 * 1024**2"))
    monkeypatch.setattr(html_blocks, "__file__", str(script))
    assert _refused(tmp_path, "<p>a" * 3_000_000) == "html_structure_invalid"


def _run_child(tmp_path: Path, code: str, **limits) -> tuple[int, bytes]:
    script = tmp_path / "child.py"
    script.write_text(f"import sys, time\n{code}\n", encoding="utf-8")
    options = {"timeout_seconds": 30, "max_output_bytes": 100, **limits}
    return run_isolated(script, tmp_path, **options)


def test_child_reports_its_output_and_exit_code(tmp_path) -> None:
    code = "sys.stdout.write('a' * 100); sys.exit(3)"
    assert _run_child(tmp_path, code) == (3, b"a" * 100)
    # What it writes to standard error neither blocks it nor is kept.
    code = "sys.stderr.write('a' * 10_000_000); sys.stdout.write('b')"
    assert _run_child(tmp_path, code) == (0, b"b")


def test_child_that_prints_too_much_or_hangs_is_killed(tmp_path) -> None:
    started = time.monotonic()
    with pytest.raises(ChildOutputError):
        _run_child(tmp_path, "while True: sys.stdout.write('a' * 65536)")
    with pytest.raises(ChildTimeoutError):
        _run_child(tmp_path, "time.sleep(60)", timeout_seconds=0.5)
    assert time.monotonic() - started < 25
