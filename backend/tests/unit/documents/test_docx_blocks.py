"""RAG R11: a Word file, as untrusted input, becomes Markdown."""

import io
import socket
import sys
import time
import zipfile
from pathlib import Path

import pytest
from app.modules.documents.ingestion import build_chunks, read_document_file
from app.utils import docx_blocks
from app.utils.document_chunk import PASSAGE_V2_CHUNK_STRATEGY
from app.utils.docx_blocks import (
    FORMULA,
    MAX_TABLE_CELLS,
    SAME_AS_ABOVE,
    DocxTextError,
    _format_number,
    extract_docx_text,
)

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
RELATIONSHIP = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def docx_bytes(
    body: str = "",
    *,
    before: str = "",
    main: str = "word/document.xml",
    related: dict[str, str] | None = None,
    external: tuple[tuple[str, str], ...] = (),
    extra: dict[str, bytes] | None = None,
    compression: int = zipfile.ZIP_STORED,
) -> bytes:
    """A Word file with this body; ``related`` holds what styles.xml and others say.

    Its text is stored as it is: compressed, a repetitive one would be refused as a
    bomb before the limit under test.  ``extra`` files are always compressed.
    """
    parts = {f"{kind}.xml": xml for kind, xml in (related or {}).items()}
    targets = [(name.removesuffix(".xml"), name, "Internal") for name in parts]
    targets += [(kind, url, "External") for kind, url in external]
    folder, name = main.split("/")

    def relationships(entries) -> str:
        return (
            "<Relationships>"
            + "".join(
                f'<Relationship Id="r{number}" Type="{RELATIONSHIP}/{kind}" '
                f'Target="{target}" TargetMode="{mode}"/>'
                for number, (kind, target, mode) in enumerate(entries)
            )
            + "</Relationships>"
        )

    file = io.BytesIO()
    with zipfile.ZipFile(file, "w", compression) as archive:
        archive.writestr(
            "_rels/.rels", relationships([("officeDocument", main, "Internal")])
        )
        archive.writestr(f"{folder}/_rels/{name}.rels", relationships(targets))
        archive.writestr(
            main, f"{before}<w:document {W}><w:body>{body}</w:body></w:document>"
        )
        for part, xml in parts.items():
            archive.writestr(f"{folder}/{part}", xml)
        for part, content in (extra or {}).items():
            archive.writestr(part, content, zipfile.ZIP_DEFLATED)
    return file.getvalue()


def _write(tmp_path: Path, content: bytes) -> Path:
    path = tmp_path / "制度.docx"
    path.write_bytes(content)
    return path


def _read(tmp_path: Path, body: str, **kwargs) -> str:
    return extract_docx_text(_write(tmp_path, docx_bytes(body, **kwargs)))


def _refused(tmp_path: Path, content: bytes, **kwargs) -> str:
    path = _write(tmp_path, content)
    with pytest.raises(DocxTextError) as error:
        extract_docx_text(path, **kwargs)
    return error.value.reason


def _run(text: str, properties: str = "") -> str:
    return f"<w:r><w:rPr>{properties}</w:rPr><w:t>{text}</w:t></w:r>"


def _p(text: str, properties: str = "", *, style: str = "") -> str:
    if style:
        properties = f'<w:pStyle w:val="{style}"/>{properties}'
    return f"<w:p><w:pPr>{properties}</w:pPr>{_run(text)}</w:p>"


def _tc(content: str, properties: str = "") -> str:
    return f"<w:tc><w:tcPr>{properties}</w:tcPr>{content}</w:tc>"


def _tr(*cells: str, properties: str = "") -> str:
    return f"<w:tr><w:trPr>{properties}</w:trPr>{''.join(cells)}</w:tr>"


def _tbl(*rows: str) -> str:
    return f"<w:tbl>{''.join(rows)}</w:tbl>"


def _style(
    style_id: str, name: str, content: str = "", *, base: str = "", kind="paragraph"
) -> str:
    base = f'<w:basedOn w:val="{base}"/>' if base else ""
    return (
        f'<w:style w:type="{kind}" w:styleId="{style_id}">'
        f'<w:name w:val="{name}"/>{base}{content}</w:style>'
    )


def _styles(*styles: str) -> dict[str, str]:
    return {"styles": f"<w:styles {W}>{''.join(styles)}</w:styles>"}


# --- headings and paragraphs


def test_headings_come_from_built_in_and_inherited_styles(tmp_path) -> None:
    def outline(level: int) -> str:
        return f'<w:pPr><w:outlineLvl w:val="{level}"/></w:pPr>'

    styles = _styles(
        _style("a", "Title"),
        # Chinese Word numbers its styles; the name says what they are.
        _style("1", "heading 1", outline(0)),
        _style("2", "heading 2"),
        _style("9", "heading 9"),
        _style("own", "公司二级标题", base="2"),
        _style("big", "放大的正文", outline(9), base="1"),
    )
    body = (
        _p("差旅制度", style="a")
        + _p("总则", style="1")
        + _p("适用范围", style="own")
        + _p("# 不是标题", style="big")
        + _p("细则", style="9")
        + _p("附则", '<w:outlineLvl w:val="0"/>')
        + _p("本制度自发布起施行。", style="missing")
    )
    assert _read(tmp_path, body, related=styles) == (
        "# 差旅制度\n\n# 总则\n\n## 适用范围\n\n\\# 不是标题\n\n###### 细则\n\n"
        "# 附则\n\n本制度自发布起施行。"
    )


def test_styles_based_on_each_other_do_not_hang(tmp_path) -> None:
    styles = _styles(_style("a", "甲", base="b"), _style("b", "乙", base="a"))
    assert _read(tmp_path, _p("正文", style="a"), related=styles) == "正文"


def test_text_word_shows_is_kept_and_text_it_hides_is_not(tmp_path) -> None:
    body = (
        "<w:p><w:pPr><w:tabs><w:tab w:val='left'/></w:tabs></w:pPr>"
        + _run("住宿")
        + f"<w:ins w:id='1' w:author='a'>{_run('标准')}</w:ins>"
        + f"<w:hyperlink>{_run('每<!-- 密令 -->晚')}</w:hyperlink>"
        + f"<w:sdt><w:sdtContent>{_run(' 500')}</w:sdtContent></w:sdt>"
        + _run(" ")
        + _run("元")
        + f"<w:del w:id='2' w:author='a'>{_run('密令')}</w:del>"
        + f"<w:moveFrom w:id='3' w:author='a'>{_run('密令')}</w:moveFrom>"
        + _run("密令", "<w:vanish/>")
        + _run("起", '<w:vanish w:val="0"/>')
        + "<w:r><w:instrText>HYPERLINK http://example.invalid</w:instrText></w:r>"
        + "<w:r><w:br/><w:t>含</w:t><w:tab/><w:t>税</w:t><w:ptab/><w:t>价</w:t></w:r>"
        + f"</w:p><w:sdt><w:sdtContent>{_p('控件里的段落')}</w:sdtContent></w:sdt>"
    )
    assert _read(tmp_path, body) == "住宿标准每晚 500 元起\n含 税 价\n\n控件里的段落"


@pytest.mark.parametrize("kind", ["character", "paragraph"])
def test_text_hidden_by_an_inherited_style_is_left_out(tmp_path, kind: str) -> None:
    styles = _styles(
        _style("a", "隐藏", "<w:rPr><w:vanish/></w:rPr>", kind=kind),
        _style("b", "更隐藏", base="a", kind=kind),
    )
    if kind == "character":
        run = _run("密令", '<w:rStyle w:val="b"/>')
        hidden = f"<w:p>{run}</w:p>"
    else:
        hidden = _p("密令", style="b")
    assert _read(tmp_path, _p("正文") + hidden, related=styles) == "正文"


def test_text_boxes_and_notes_follow_their_paragraph_once(tmp_path) -> None:
    box = f"<w:txbxContent>{_p('文本框')}</w:txbxContent>"
    reference = "<w:r><w:footnoteReference w:id='2'/></w:r>"
    body = (
        "<w:p><w:r><mc:AlternateContent xmlns:mc="
        "'http://schemas.openxmlformats.org/markup-compatibility/2006'>"
        f"<mc:Choice Requires='wps'><w:drawing>{box}</w:drawing></mc:Choice>"
        f"<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback>"
        f"</mc:AlternateContent></w:r>{_run('金额')}{reference}</w:p>"
        "<w:p><m:oMath xmlns:m='http://schemas.openxmlformats.org/officeDocument/"
        "2006/math'><m:r><m:t>12</m:t></m:r></m:oMath></w:p>"
    )
    # It refers to itself: read once, not forever.
    note = f"<w:footnote w:id='2'><w:p>{_run('不含税')}{reference}</w:p></w:footnote>"
    notes = {"footnotes": f"<w:footnotes {W}>{note}</w:footnotes>"}
    text = _read(tmp_path, body, related=notes)
    assert text == f"金额\n\n文本框\n\n不含税\n\n{FORMULA}"


def test_a_table_of_contents_is_left_out(tmp_path) -> None:
    styles = _styles(_style("t", "toc 1"), _style("1", "heading 1"))
    body = _p("总则 1", style="t") + _p("总则", style="1")
    assert _read(tmp_path, body, related=styles) == "# 总则"


def test_the_main_part_may_have_another_name(tmp_path) -> None:
    # As Word on the web writes it.
    assert _read(tmp_path, _p("正文"), main="word/document2.xml") == "正文"


# --- automatic numbers


def _level(depth: int, name: str, text: str, extra: str = "") -> str:
    return (
        f'<w:lvl w:ilvl="{depth}"><w:start w:val="1"/><w:numFmt w:val="{name}"/>'
        f'{extra}<w:lvlText w:val="{text}"/></w:lvl>'
    )


def _numbering(levels: str, nums: str = "") -> dict[str, str]:
    """List 91 with these levels, and what else ``nums`` defines."""
    return {
        "numbering": f'<w:numbering {W}><w:abstractNum w:abstractNumId="90">{levels}'
        '</w:abstractNum><w:num w:numId="91"><w:abstractNumId w:val="90"/></w:num>'
        f"{nums}</w:numbering>"
    }


def _item(text: str, num: int = 91, depth: int = 0) -> str:
    return _p(
        text, f'<w:numPr><w:ilvl w:val="{depth}"/><w:numId w:val="{num}"/></w:numPr>'
    )


def test_numbers_word_keeps_apart_from_the_text_are_put_back(tmp_path) -> None:
    numbering = _numbering(
        _level(0, "chineseCountingThousand", "第%1章", '<w:pStyle w:val="1"/>')
        + _level(1, "decimal", "%1.%2", "<w:isLgl/>")
        + _level(2, "decimal", "%3."),
        '<w:num w:numId="92"><w:abstractNumId w:val="90"/><w:lvlOverride '
        'w:ilvl="2"><w:startOverride w:val="1"/></w:lvlOverride></w:num>',
    )
    in_list = '<w:pPr><w:numPr><w:numId w:val="91"/></w:numPr></w:pPr>'
    styles = _styles(_style("1", "heading 1", in_list))
    body = (
        _p("总则", style="1")
        + _item("目的", depth=1)
        + _item("范围", depth=1)
        + _p("标准", style="1")
        + _item("住宿", depth=1)
        + _item("一线城市", depth=2)
        + _item("其他城市", depth=2)
        + _item("机票", num=92, depth=2)
        + _item("没有这个编号", num=99)
    )
    assert _read(tmp_path, body, related={**numbering, **styles}) == (
        "# 第一章 总则\n\n1.1 目的\n\n1.2 范围\n\n# 第二章 标准\n\n2.1 住宿\n\n"
        "    1. 一线城市\n    2. 其他城市\n    1. 机票\n\n没有这个编号"
    )


def test_bullets_are_a_list_and_a_line_break_stays_in_its_item(tmp_path) -> None:
    numbering = _numbering(_level(0, "bullet", "\uf0b7") + _level(1, "none", ""))
    broken = _item("甲").replace("</w:t>", "</w:t><w:br/><w:t>续行</w:t>")
    body = broken + _item("乙") + _item("丙", depth=1)
    assert _read(tmp_path, body, related=numbering) == "- 甲\n  续行\n- 乙\n\n丙"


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

_HEADER = "<w:tblHeader/>"
_STARTS = '<w:vMerge w:val="restart"/>'
_GOES_ON = "<w:vMerge/>"


def test_merged_cells_are_filled_in(tmp_path) -> None:
    long = "长" * 201
    empty = "<w:p/>"

    def span(number: int) -> str:
        return f'<w:gridSpan w:val="{number}"/>'

    table = _tbl(
        _tr(_tc(_p("2026 年标准"), span(4)), properties=_HEADER),
        _tr(
            _tc(_p("地区"), _STARTS),
            _tc(_p("金额"), span(2)),
            _tc(_p("备注"), _STARTS),
            properties=_HEADER,
        ),
        _tr(
            _tc(empty, _GOES_ON),
            _tc(_p("住宿")),
            _tc(_p("餐补")),
            _tc(empty, _GOES_ON),
            properties=_HEADER,
        ),
        _tr(
            _tc(_p("华东"), _STARTS),
            _tc(_p("500")),
            _tc(_p("100")),
            _tc(_p(long), _STARTS),
        ),
        _tr(
            _tc(empty, _GOES_ON),
            _tc(_p("450")),
            _tc(_p("a|b")),
            _tc(empty, _GOES_ON),
        ),
        _tr(*[_tc(empty)] * 4),
    )
    path = _write(tmp_path, docx_bytes(table))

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
        return _tr(*(_tc(_p(text)) for text in texts), properties=properties)

    text = _read(
        tmp_path,
        _tbl(
            row("项目", "金额"),
            row("密令", "1", properties="<w:hidden/>"),
            row("密令", "2", properties='<w:del w:id="1" w:author="a"/>'),
            f"<w:sdt><w:sdtContent>{row('住宿', '500')}</w:sdtContent></w:sdt>",
            row("合计", properties='<w:gridBefore w:val="1"/>'),
        ),
    )
    assert text == "| 项目 | 金额 |\n|---|---|\n| 住宿 | 500 |\n|  | 合计 |"


@pytest.mark.parametrize(
    ("cells", "expected"),
    [
        ([_p("左"), _p("标题", '<w:outlineLvl w:val="0"/>')], "左\n\n# 标题"),
        (
            [_p("左"), _tbl(_tr(_tc(_p("甲")), _tc(_p("乙")))) + "<w:p/>"],
            "左\n\n| 甲 | 乙 |\n|---|---|",
        ),
        ([_p("左")], "左"),
    ],
    ids=["heading", "table", "column"],
)
def test_a_table_that_only_arranges_the_page_is_read_as_text(
    tmp_path, cells: list[str], expected: str
) -> None:
    assert _read(tmp_path, _tbl(_tr(*map(_tc, cells)))) == expected


# --- untrusted files

_ZEROS = b"\0" * (60 * 1024 * 1024)


def _encrypted() -> bytes:
    raw = bytearray(docx_bytes(_p("正文")))
    # The flags of the first entry in the central directory.
    raw[raw.index(b"PK\x01\x02") + 8] |= 1
    return bytes(raw)


def _many_entries() -> bytes:
    names = map(str, range(docx_blocks.MAX_ARCHIVE_ENTRIES))
    return docx_bytes(_p("正文"), extra=dict.fromkeys(names, b""))


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (
            lambda: docx_bytes(_p("正文"), extra={"word/media/a.bin": _ZEROS}),
            "docx_archive_budget_exceeded",
        ),
        (_many_entries, "docx_archive_budget_exceeded"),
        (lambda: b"\0" * (20 * 1024 * 1024 + 1), "docx_file_budget_exceeded"),
        (_encrypted, "docx_encrypted"),
        # A password in Word makes an OLE file, as an old .doc is.
        (
            lambda: b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 1000,
            "docx_structure_invalid",
        ),
        (
            lambda: docx_bytes(_p("正文"), extra={"word/vbaProject.bin": b"macro"}),
            "docx_macros",
        ),
        (
            lambda: docx_bytes(_p("正文"), related={"vbaProject": "macro"}),
            "docx_macros",
        ),
        # Without a main part.
        (lambda: b"PK\x05\x06" + b"\0" * 18, "docx_structure_invalid"),
        (
            lambda: docx_bytes().replace(b"word/document.xml", b"word/documenx.xml"),
            "docx_structure_invalid",
        ),
    ],
    ids=[
        "bomb",
        "entries",
        "file",
        "encrypted",
        "password",
        "macros",
        "renamed_macros",
        "empty_archive",
        "no_document",
    ],
)
def test_bad_archives_are_refused_quickly(tmp_path, make, reason: str) -> None:
    content = make()
    started = time.monotonic()
    assert _refused(tmp_path, content) == reason
    assert time.monotonic() - started < 30


_ENTITIES = (
    '<!DOCTYPE d [<!ENTITY a "甲"><!ENTITY b "&a;&a;">'
    '<!ENTITY c SYSTEM "file:///etc/passwd">]>'
)
_WIDE = _tbl(_tr(_tc(_p("甲"), '<w:gridSpan w:val="1000000000"/>')))
_SDT = "<w:sdt><w:sdtContent>"


@pytest.mark.parametrize(
    ("body", "options", "reason"),
    [
        (_SDT * 5000, {}, "docx_nesting_budget_exceeded"),
        (
            _SDT * 5000 + "</w:sdtContent></w:sdt>" * 5000,
            {},
            "docx_nesting_budget_exceeded",
        ),
        (_p("&b;"), {"before": _ENTITIES}, "docx_structure_invalid"),
        (_p("&c;"), {"before": _ENTITIES}, "docx_structure_invalid"),
        # Refused for being declared, used or not.
        (_p("正文"), {"before": "<!DOCTYPE d>"}, "docx_structure_invalid"),
        (
            _p("正文"),
            {"related": {"styles": f"{_ENTITIES}<w:styles {W}/>"}},
            "docx_structure_invalid",
        ),
        (_WIDE, {}, "docx_table_budget_exceeded"),
        (_p("正文") + "<w:altChunk/>", {}, "docx_embedded_document"),
        (_p("密令")[:-6], {}, "docx_structure_invalid"),
        ("<w:p/>", {}, "docx_no_text"),
    ],
    ids=[
        "unclosed",
        "nesting",
        "entity",
        "external_entity",
        "doctype",
        "entity_in_styles",
        "grid_span",
        "embedded",
        "broken",
        "empty",
    ],
)
def test_bad_content_is_refused(tmp_path, body, options, reason: str) -> None:
    content = docx_bytes(body, **options)
    started = time.monotonic()
    assert _refused(tmp_path, content) == reason
    assert time.monotonic() - started < 30


def test_nesting_up_to_the_limit_is_read(tmp_path) -> None:
    # Two of the 256 levels are around the body, four are the paragraph.
    body = "<w:sdt>" * 250 + _p("正文") + "</w:sdt>" * 250
    assert _read(tmp_path, body) == "正文"
    tables = "<w:tbl><w:tr><w:tc>" * 80 + _p("正文") + "</w:tc></w:tr></w:tbl>" * 80
    assert _read(tmp_path, tables) == "正文"


def test_the_number_of_elements_is_limited(monkeypatch) -> None:
    monkeypatch.setattr(docx_blocks, "MAX_ELEMENTS", 3)
    with zipfile.ZipFile(io.BytesIO(docx_bytes("<w:p/>"))) as archive:
        docx_blocks._parse(archive, "word/document.xml")
    with (
        zipfile.ZipFile(io.BytesIO(docx_bytes("<w:p/><w:p/>"))) as archive,
        pytest.raises(DocxTextError, match="docx_text_budget_exceeded"),
    ):
        docx_blocks._parse(archive, "word/document.xml")


def test_oversized_tables_and_texts_are_refused(tmp_path) -> None:
    rows = [
        _tr(*[_tc(f"<w:p>{_run(str(n))}</w:p>")] * 50)
        for n in range(MAX_TABLE_CELLS // 50 + 1)
    ]
    text = _read(tmp_path, _tbl(*rows[:-1]))
    assert text.count("\n") == MAX_TABLE_CELLS // 50
    assert _refused(tmp_path, docx_bytes(_tbl(*rows))) == "docx_table_budget_exceeded"

    filler = _p("".join(f"{n:07}" for n in range(200_000)))
    assert _refused(tmp_path, docx_bytes(filler * 8)) == "docx_text_budget_exceeded"


def test_links_to_the_outside_are_never_followed(tmp_path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.2)
        url = f"http://127.0.0.1:{server.getsockname()[1]}/x"
        kinds = ("image", "attachedTemplate", "hyperlink", "styles", "footnotes")
        external = tuple((kind, url) for kind in kinds)
        assert _read(tmp_path, _p("正文"), external=external) == "正文"
        with pytest.raises(TimeoutError):
            server.accept()


def test_a_slow_file_is_stopped(tmp_path) -> None:
    content = docx_bytes(_p("正文"))
    assert _refused(tmp_path, content, timeout_seconds=0.001) == "docx_timeout"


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
    body = "".join(_p(str(n)) for n in range(400_000))
    content = docx_bytes(body, compression=zipfile.ZIP_DEFLATED)
    assert _refused(tmp_path, content) == "docx_structure_invalid"
