"""RAG R11: a Word file, as untrusted input, becomes Markdown."""

import socket
import subprocess
import sys
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.core.settings import get_settings
from app.modules.documents import ingestion
from app.modules.documents.ingestion import (
    build_chunks,
    read_document_file,
    read_document_groups,
)
from app.modules.documents.models import Documents
from app.utils import docx_blocks
from app.utils.document_chunk import PASSAGE_V2_CHUNK_STRATEGY
from app.utils.docx_blocks import (
    FORMULA,
    MAX_TABLE_CELLS,
    SAME_AS_ABOVE,
    DocxTextError,
    _format_number,
    check_docx_archive,
    extract_docx_text,
)
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.opc.constants import CONTENT_TYPE, RELATIONSHIP_TYPE
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml.ns import nsdecls
from docx.oxml.parser import parse_xml

W = nsdecls("w")


def _save(tmp_path: Path, document) -> Path:
    path = tmp_path / "制度.docx"
    document.save(str(path))
    return path


def _add(document, *elements: str) -> None:
    """Append raw XML to the body, before its closing section properties."""
    for element in elements:
        name, rest = element[1:].split(">", 1)
        closed = name.endswith("/")
        opening = f"<{name.rstrip('/')} {W}{'/' if closed else ''}>"
        document.element.body.insert(-1, parse_xml(opening + rest))


def _body(tmp_path: Path, *elements: str) -> str:
    document = Document()
    _add(document, *elements)
    return extract_docx_text(_save(tmp_path, document))


def _run(text: str, properties: str = "") -> str:
    return (
        f'<w:r><w:rPr>{properties}</w:rPr><w:t xml:space="preserve">{text}</w:t></w:r>'
    )


def _p(text: str, properties: str = "") -> str:
    return f"<w:p><w:pPr>{properties}</w:pPr>{_run(text)}</w:p>"


def _tc(content: str, properties: str = "") -> str:
    return f"<w:tc><w:tcPr>{properties}</w:tcPr>{content}</w:tc>"


def _repack(path: Path, *, drop: str = "", rename: str = "", **replace: str) -> None:
    """Rewrite the archive; ``replace`` maps "document" to the new word/document.xml."""
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    parts.pop(drop, None)
    for part, text in replace.items():
        parts[f"word/{part}.xml"] = text.encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)


def _refused(path: Path, read=extract_docx_text, **kwargs) -> str:
    with pytest.raises(DocxTextError) as error:
        read(path, **kwargs)
    return error.value.reason


# --- headings and paragraphs


def test_headings_come_from_built_in_and_inherited_styles(tmp_path) -> None:
    document = Document()
    custom = document.styles.add_style("公司二级标题", WD_STYLE_TYPE.PARAGRAPH)
    custom.base_style = document.styles["Heading 2"]
    plain = document.styles.add_style("放大的正文", WD_STYLE_TYPE.PARAGRAPH)
    plain.base_style = document.styles["Heading 1"]
    plain.element.get_or_add_pPr().append(parse_xml(f'<w:outlineLvl {W} w:val="9"/>'))
    document.add_heading("差旅制度", 0)
    document.add_heading("总则", 1)
    document.add_paragraph("适用范围", style=custom)
    document.add_paragraph("# 不是标题", style=plain)
    document.add_heading("细则", 9)
    _add(document, _p("附则", '<w:outlineLvl w:val="0"/>'), _p("本制度自发布起施行。"))

    assert extract_docx_text(_save(tmp_path, document)) == (
        "# 差旅制度\n\n# 总则\n\n## 适用范围\n\n\\# 不是标题\n\n###### 细则\n\n"
        "# 附则\n\n本制度自发布起施行。"
    )


def test_styles_based_on_each_other_do_not_hang(tmp_path) -> None:
    document = Document()
    first = document.styles.add_style("甲", WD_STYLE_TYPE.PARAGRAPH)
    second = document.styles.add_style("乙", WD_STYLE_TYPE.PARAGRAPH)
    first.base_style, second.base_style = second, first
    document.add_paragraph("正文", style=first)
    assert extract_docx_text(_save(tmp_path, document)) == "正文"


def test_text_word_shows_is_kept_and_text_it_hides_is_not(tmp_path) -> None:
    text = _body(
        tmp_path,
        "<w:p>"
        + _run("住宿")
        + f"<w:ins w:id='1' w:author='a'>{_run('标准')}</w:ins>"
        + f"<w:hyperlink>{_run('每晚')}</w:hyperlink>"
        + f"<w:sdt><w:sdtContent>{_run(' 500')}</w:sdtContent></w:sdt>"
        + _run(" ")
        + _run("元")
        + f"<w:del w:id='2' w:author='a'>{_run('密令')}</w:del>"
        + f"<w:moveFrom w:id='3' w:author='a'>{_run('密令')}</w:moveFrom>"
        + _run("密令", "<w:vanish/>")
        + _run("起", '<w:vanish w:val="0"/>')
        + "<w:r><w:instrText>HYPERLINK http://example.invalid</w:instrText></w:r>"
        + "<w:r><w:br/><w:t>含</w:t><w:tab/><w:t>税</w:t></w:r>"
        + "</w:p>",
        f"<w:sdt><w:sdtContent>{_p('控件里的段落')}</w:sdtContent></w:sdt>",
    )
    assert text == "住宿标准每晚 500 元起\n含 税\n\n控件里的段落"


@pytest.mark.parametrize("kind", ["CHARACTER", "PARAGRAPH"])
def test_text_hidden_by_an_inherited_style_is_left_out(tmp_path, kind: str) -> None:
    document = Document()
    base = document.styles.add_style("隐藏", getattr(WD_STYLE_TYPE, kind))
    base.font.hidden = True
    style = document.styles.add_style("更隐藏", getattr(WD_STYLE_TYPE, kind))
    style.base_style = base
    paragraph = document.add_paragraph("正文")
    if kind == "CHARACTER":
        paragraph.add_run("密令", style=style)
    else:
        document.add_paragraph("密令", style=style)
    assert extract_docx_text(_save(tmp_path, document)) == "正文"


def test_text_boxes_and_notes_follow_their_paragraph_once(tmp_path) -> None:
    box = f"<w:txbxContent>{_p('文本框')}</w:txbxContent>"
    mc = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    document = Document()
    _add(
        document,
        f"<w:p><w:r><mc:AlternateContent {mc}>"
        f"<mc:Choice Requires='wps'><w:drawing>{box}</w:drawing></mc:Choice>"
        f"<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback>"
        f"</mc:AlternateContent></w:r>{_run('金额')}"
        "<w:r><w:footnoteReference w:id='2'/></w:r></w:p>",
        "<w:p><m:oMath xmlns:m='http://schemas.openxmlformats.org/officeDocument/"
        "2006/math'><m:r><m:t>12</m:t></m:r></m:oMath></w:p>",
    )
    # It refers to itself: read once, not forever.
    note = f"<w:p>{_run('不含税')}<w:r><w:footnoteReference w:id='2'/></w:r></w:p>"
    document.part.relate_to(
        Part(
            PackURI("/word/footnotes.xml"),
            CONTENT_TYPE.WML_FOOTNOTES,
            f"<w:footnotes {W}><w:footnote w:id='2'>{note}</w:footnote>"
            "</w:footnotes>".encode(),
            document.part.package,
        ),
        RELATIONSHIP_TYPE.FOOTNOTES,
    )
    text = extract_docx_text(_save(tmp_path, document))
    assert text == f"金额\n\n文本框\n\n不含税\n\n{FORMULA}"


def test_a_table_of_contents_is_left_out(tmp_path) -> None:
    document = Document()
    contents = document.styles.add_style("toc 1", WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("总则\t1", style=contents)
    document.add_heading("总则", 1)
    assert extract_docx_text(_save(tmp_path, document)) == "# 总则"


# --- automatic numbers


def _level(depth: int, name: str, text: str, extra: str = "") -> str:
    return (
        f'<w:lvl w:ilvl="{depth}"><w:start w:val="1"/><w:numFmt w:val="{name}"/>'
        f'{extra}<w:lvlText w:val="{text}"/></w:lvl>'
    )


def _numbered(document, levels: str, nums: str = "") -> None:
    """List 91 with these levels, and what else ``nums`` defines."""
    root = document.part.numbering_part.element
    for child in list(root):
        root.remove(child)
    xml = (
        f'<w:numbering {W}><w:abstractNum w:abstractNumId="90">{levels}'
        '</w:abstractNum><w:num w:numId="91"><w:abstractNumId w:val="90"/></w:num>'
        f"{nums}</w:numbering>"
    )
    for child in list(parse_xml(xml)):
        root.append(child)


def _item(text: str, num: int = 91, depth: int = 0) -> str:
    return _p(
        text, f'<w:numPr><w:ilvl w:val="{depth}"/><w:numId w:val="{num}"/></w:numPr>'
    )


def test_numbers_word_keeps_apart_from_the_text_are_put_back(tmp_path) -> None:
    document = Document()
    _numbered(
        document,
        _level(0, "chineseCountingThousand", "第%1章", '<w:pStyle w:val="Heading1"/>')
        + _level(1, "decimal", "%1.%2", "<w:isLgl/>")
        + _level(2, "decimal", "%3."),
        '<w:num w:numId="92"><w:abstractNumId w:val="90"/><w:lvlOverride '
        'w:ilvl="2"><w:startOverride w:val="1"/></w:lvlOverride></w:num>',
    )
    properties = document.styles["Heading 1"].element.get_or_add_pPr()
    properties.append(parse_xml(f'<w:numPr {W}><w:numId w:val="91"/></w:numPr>'))
    document.add_heading("总则", 1)
    _add(document, _item("目的", depth=1), _item("范围", depth=1))
    document.add_heading("标准", 1)
    _add(
        document,
        _item("住宿", depth=1),
        _item("一线城市", depth=2),
        _item("其他城市", depth=2),
        _item("机票", num=92, depth=2),
        _item("没有这个编号", num=99),
    )
    assert extract_docx_text(_save(tmp_path, document)) == (
        "# 第一章 总则\n\n1.1 目的\n\n1.2 范围\n\n# 第二章 标准\n\n2.1 住宿\n\n"
        "    1. 一线城市\n    2. 其他城市\n    1. 机票\n\n没有这个编号"
    )


def test_bullets_are_a_list_and_a_line_break_stays_in_its_item(tmp_path) -> None:
    document = Document()
    _numbered(document, _level(0, "bullet", "\uf0b7") + _level(1, "none", ""))
    broken = _item("甲").replace("</w:t>", "</w:t><w:br/><w:t>续行</w:t>")
    _add(document, broken, _item("乙"), _item("丙", depth=1))
    assert extract_docx_text(_save(tmp_path, document)) == ("- 甲\n  续行\n- 乙\n\n丙")


@pytest.mark.parametrize(
    ("number", "name", "text"),
    [
        *zip(
            (1, 10, 12, 20, 105, 110, 1001),
            ["chineseCounting"] * 7,
            ("一", "十", "十二", "二十", "一百零五", "一百一十", "一千零一"),
        ),
        (28, "upperLetter", "BB"),
        (1994, "upperRoman", "MCMXCIV"),
        (4, "lowerRoman", "iv"),
        (3, "decimalEnclosedCircleChinese", "③"),
        (7, "decimalZero", "07"),
        (7, "ordinalText", "7"),
        (10**9, "lowerLetter", "1000000000"),
        (0, "chineseCounting", "0"),
    ],
)
def test_number_formats(number: int, name: str, text: str) -> None:
    assert _format_number(number, name) == text


# --- tables


def test_merged_cells_are_filled_in(tmp_path) -> None:
    long = "长" * 201
    document = Document()
    table = document.add_table(rows=6, cols=4)
    texts = [
        ["2026 年标准", "", "", ""],
        ["地区", "金额", "", "备注"],
        ["", "住宿", "餐补", ""],
        ["华东", "500", "100", long],
        ["", "450", "a|b", ""],
        ["", "", "", ""],
    ]
    for row, line in zip(table.rows, texts):
        for cell, text in zip(row.cells, line):
            cell.text = text
    table.cell(0, 0).merge(table.cell(0, 3))
    table.cell(1, 0).merge(table.cell(2, 0))
    table.cell(1, 1).merge(table.cell(1, 2))
    table.cell(1, 3).merge(table.cell(2, 3))
    table.cell(3, 0).merge(table.cell(4, 0))
    table.cell(3, 3).merge(table.cell(4, 3))
    for row in table.rows[:3]:
        row._tr.get_or_add_trPr().append(parse_xml(f"<w:tblHeader {W}/>"))

    path = _save(tmp_path, document)

    assert extract_docx_text(path) == (
        "2026 年标准\n\n"
        "| 地区 | 金额/住宿 | 金额/餐补 | 备注 |\n|---|---|---|---|\n"
        f"| 华东 | 500 | 100 | {long} |\n"
        f"| 华东 | 450 | a\\|b | {SAME_AS_ABOVE} |"
    )
    _, chunks = build_chunks(
        read_document_file(path, document_name="制度", as_blocks=True).groups,
        document_name="制度",
        file_type=".DOCX",
        count=len,
    )
    tables = [c for c in chunks[PASSAGE_V2_CHUNK_STRATEGY] if c.tables]
    assert tables
    assert all("地区" in c.content and c.page_number is None for c in tables)


def test_rows_word_does_not_show_are_left_out(tmp_path) -> None:
    def row(*texts: str, properties: str = "") -> str:
        cells = "".join(_tc(_p(text)) for text in texts)
        return f"<w:tr><w:trPr>{properties}</w:trPr>{cells}</w:tr>"

    text = _body(
        tmp_path,
        "<w:tbl>"
        + row("项目", "金额")
        + row("密令", "1", properties="<w:hidden/>")
        + row("密令", "2", properties='<w:del w:id="1" w:author="a"/>')
        + f"<w:sdt><w:sdtContent>{row('住宿', '500')}</w:sdtContent></w:sdt>"
        + row("合计", properties='<w:gridBefore w:val="1"/>')
        + "</w:tbl>",
    )
    assert text == "| 项目 | 金额 |\n|---|---|\n| 住宿 | 500 |\n|  | 合计 |"


@pytest.mark.parametrize("inner", ["heading", "table", "column"])
def test_a_table_that_only_arranges_the_page_is_read_as_text(tmp_path, inner) -> None:
    document = Document()
    table = document.add_table(rows=1, cols=1 if inner == "column" else 2)
    first, last = table.rows[0].cells[0], table.rows[0].cells[-1]
    first.text = "左"
    if inner == "heading":
        last.add_paragraph("标题", style="Heading 1")
        expected = "左\n\n# 标题"
    elif inner == "table":
        nested = last.add_table(rows=1, cols=2)
        nested.cell(0, 0).text, nested.cell(0, 1).text = "甲", "乙"
        expected = "左\n\n| 甲 | 乙 |\n|---|---|"
    else:
        expected = "左"
    assert extract_docx_text(_save(tmp_path, document)) == expected


# --- untrusted files


def test_what_the_entry_refuses(tmp_path) -> None:
    def packed(name: str, content: bytes) -> Path:
        path = _save(tmp_path, Document())
        with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(name, content)
        return path

    check_docx_archive(_save(tmp_path, Document()))

    bomb = packed("word/media/a.bin", b"\0" * (60 * 1024 * 1024))
    assert bomb.stat().st_size < 1024 * 1024
    assert _refused(bomb, check_docx_archive) == "docx_archive_budget_exceeded"

    macros = packed("word/vbaProject.bin", b"macro")
    assert _refused(macros, check_docx_archive) == "docx_macros"

    missing = _save(tmp_path, Document())
    _repack(missing, drop="word/document.xml")
    assert _refused(missing, check_docx_archive) == "docx_structure_invalid"

    encrypted = _save(tmp_path, Document())
    raw = bytearray(encrypted.read_bytes())
    # The flags of the first entry in the central directory.
    raw[raw.index(b"PK\x01\x02") + 8] |= 1
    encrypted.write_bytes(raw)
    assert _refused(encrypted, check_docx_archive) == "docx_encrypted"

    # A password in Word makes an OLE file, as an old .doc is.
    encrypted.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 1000)
    assert _refused(encrypted, check_docx_archive) == "docx_structure_invalid"

    encrypted.write_bytes(b"\0" * (docx_blocks.MAX_FILE_BYTES + 1))
    assert _refused(encrypted, check_docx_archive) == "docx_file_budget_exceeded"


def test_an_archive_of_very_many_entries_is_refused_quickly(tmp_path) -> None:
    path = tmp_path / "many.docx"
    with zipfile.ZipFile(path, "w") as archive:
        for number in range(docx_blocks.MAX_ARCHIVE_ENTRIES + 1):
            archive.writestr(str(number), b"")
    started = time.monotonic()
    assert _refused(path, check_docx_archive) == "docx_archive_budget_exceeded"
    assert time.monotonic() - started < 30


def test_the_reader_checks_the_archive_again(tmp_path) -> None:
    path = _save(tmp_path, Document())
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/media/a.bin", b"\0" * (60 * 1024 * 1024))
    assert _refused(path) == "docx_archive_budget_exceeded"


def _document_xml(body: str, before: str = "") -> str:
    return f"{before}<w:document {W}><w:body>{body}</w:body></w:document>"


_WIDE_CELL = _tc(_p("甲"), '<w:gridSpan w:val="1000000000"/>')
_GRID_SPAN = f"<w:tbl><w:tr>{_WIDE_CELL}</w:tr></w:tbl>"
_ENTITY = '<!DOCTYPE w:document [<!ENTITY a "{0}"><!ENTITY b SYSTEM "file:///{1}">]>'


@pytest.mark.parametrize(
    ("xml", "reason"),
    [
        (_document_xml("<w:sdt><w:sdtContent>" * 5000), "docx_structure_invalid"),
        (
            _document_xml(
                "<w:sdt><w:sdtContent>" * 5000 + "</w:sdtContent></w:sdt>" * 5000
            ),
            "docx_structure_invalid",
        ),
        (
            _document_xml("<w:p><w:r><w:t>&a;</w:t></w:r></w:p>", _ENTITY),
            "docx_structure_invalid",
        ),
        (
            _document_xml("<w:p><w:r><w:t>&b;</w:t></w:r></w:p>", _ENTITY),
            "docx_structure_invalid",
        ),
        (
            _document_xml(_GRID_SPAN),
            "docx_table_budget_exceeded",
        ),
        (
            _document_xml(_p("正文") + '<w:altChunk xmlns:r="urn:x" r:id="rId1"/>'),
            "docx_embedded_document",
        ),
        (
            _document_xml(_p("密令", '<w:pStyle w:val="x"/>')[:-6]),
            "docx_structure_invalid",
        ),
        (_document_xml("<w:p/>"), "docx_no_text"),
    ],
    ids=[
        "unclosed",
        "nesting",
        "entity",
        "external_entity",
        "grid_span",
        "embedded",
        "broken",
        "empty",
    ],
)
def test_bad_content_is_refused(tmp_path, xml: str, reason: str) -> None:
    path = _save(tmp_path, Document())
    _repack(path, document=xml)
    check_docx_archive(path)
    started = time.monotonic()
    assert _refused(path) == reason
    assert time.monotonic() - started < 30


def test_oversized_tables_and_texts_are_refused(tmp_path) -> None:
    row = "<w:tr>" + _tc("<w:p><w:r><w:t>1</w:t></w:r></w:p>") * 50 + "</w:tr>"
    # Told apart, or the archive would be refused as a bomb.
    rows = [row.replace(">1<", f">{n}<") for n in range(MAX_TABLE_CELLS // 50 + 1)]
    path = _save(tmp_path, Document())
    _repack(path, document=_document_xml(f"<w:tbl>{''.join(rows[:-1])}</w:tbl>"))
    assert extract_docx_text(path).count("\n") == MAX_TABLE_CELLS // 50
    _repack(path, document=_document_xml(f"<w:tbl>{''.join(rows)}</w:tbl>"))
    assert _refused(path) == "docx_table_budget_exceeded"

    filler = "".join(f"{n:07}" for n in range(200_000))
    _repack(path, document=_document_xml(_p(filler) * 8))
    assert _refused(path) == "docx_text_budget_exceeded"


def test_links_to_the_outside_are_never_followed(tmp_path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.2)
        url = f"http://127.0.0.1:{server.getsockname()[1]}/x"
        document = Document()
        document.add_paragraph("正文")
        for kind in ("image", "attachedTemplate", "hyperlink", "aFChunk"):
            relationship = (
                "http://schemas.openxmlformats.org/officeDocument/2006/"
                f"relationships/{kind}"
            )
            document.part.relate_to(url, relationship, is_external=True)
        assert extract_docx_text(_save(tmp_path, document)) == "正文"
        with pytest.raises(TimeoutError):
            server.accept()


def test_a_slow_file_is_stopped(tmp_path) -> None:
    path = _save(tmp_path, Document())
    assert _refused(path, timeout_seconds=0.001) == "docx_timeout"


@pytest.mark.skipif(sys.platform == "win32", reason="rlimit is POSIX only")
def test_memory_limit_ends_only_the_child(tmp_path, monkeypatch) -> None:
    script = tmp_path / "docx_blocks.py"
    source = Path(docx_blocks.__file__).read_text(encoding="utf-8")
    limit = "MAX_MEMORY_BYTES = 2 * 1024**3"
    assert limit in source
    script.write_text(
        source.replace(limit, "MAX_MEMORY_BYTES = 128 * 1024**2"), encoding="utf-8"
    )
    monkeypatch.setattr(docx_blocks, "__file__", str(script))
    path = _save(tmp_path, Document())
    paragraphs = "".join(_p(str(n)) for n in range(400_000))
    _repack(path, document=_document_xml(paragraphs))
    assert _refused(path) == "docx_structure_invalid"


# --- the API has no python-docx


def test_without_python_docx_the_entry_check_still_works(tmp_path) -> None:
    path = _save(tmp_path, Document())
    # -S leaves out every installed package.
    child = [sys.executable, "-I", "-S", str(docx_blocks.__file__), str(path)]
    check = subprocess.run([*child, "check"], capture_output=True, check=False)
    assert (check.returncode, check.stdout) == (0, b"")
    read = subprocess.run(child, capture_output=True, check=False)
    assert (read.returncode, read.stdout) == (1, b"parser_dependency_unavailable")


def test_no_service_loads_python_docx_itself() -> None:
    code = "import sys, app.main, app.tool_service.writes; print('docx' in sys.modules)"
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(docx_blocks.__file__).parents[2],
    )
    assert completed.stdout.strip().splitlines()[-1] == "False"


def test_the_api_checks_a_word_file_it_reindexes_by_its_stored_text(tmp_path) -> None:
    document = Documents(
        file_path="no/such.docx", file_type=".docx", content="# 总则\n\n正文"
    )
    settings = get_settings().model_copy(update={"storage_dir": tmp_path})
    (group,) = read_document_groups(document, settings)
    assert group.content == "# 总则\n\n正文"


class _Session:
    """What process_document_chunks needs of a session when reading fails."""

    def __init__(self, document: Documents) -> None:
        self.document = document

    def get(self, *_args) -> Documents:
        return self.document

    def rollback(self) -> None: ...

    def commit(self) -> None: ...


def test_an_empty_word_file_ends_as_failed_with_a_readable_reason(
    monkeypatch, tmp_path
) -> None:
    path = _save(tmp_path, Document())
    check_docx_archive(path)  # the entry cannot tell
    now = datetime.now(UTC)
    document = Documents(
        id=1,
        company_id=1,
        name="空.docx",
        file_type=".docx",
        file_path=path.name,
        status="processing",
        updated_at=now,
    )
    monkeypatch.setattr(ingestion, "_still_this_version", lambda *_: True)
    with pytest.raises(DocxTextError):
        ingestion.process_document_chunks(
            db=_Session(document),  # type: ignore[arg-type]
            document=document,
            settings=get_settings().model_copy(update={"storage_dir": tmp_path}),
            claimed_version=now,
        )
    assert document.status == "failed"
    assert document.error_message == "Word 文件里没有可读取的文字。"
