"""RAG R10: the pages of a PDF that are pictures are read by Tesseract."""

import shutil
import sys
import time
from io import BytesIO
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired

import pytest
from app.core.settings import get_settings
from app.modules.documents import ingestion, tasks
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.ingestion import process_document_chunks, read_document_file
from app.modules.documents.models import Documents
from app.modules.documents.schemas import DocumentOut
from app.modules.documents.search_tokens import TOKENIZERS
from app.modules.documents.vector_repository import search_keyword_chunks
from app.modules.knowledge.rag.engine import evidence_payload
from app.modules.knowledge.rag.policy import (
    PASSAGE_RETRIEVAL_POLICY,
    PASSAGE_V2_RETRIEVAL_POLICY,
)
from app.modules.knowledge.rag.retrieval import _evidence
from app.modules.reporting.schemas import CitationSource
from app.utils import child_process, pdf_ocr
from app.utils.child_process import ChildOutputError, run_tool
from app.utils.document_blocks import render_blocks
from app.utils.image_ocr import TesseractImageOcr
from app.utils.pdf_blocks import parse_pdf
from app.utils.pdf_ocr import PdfOcr
from app.utils.pdf_render import PopplerPdfPageRenderer
from app.utils.pdf_text import PdfTextError
from PIL import Image
from pypdf import PdfReader, PdfWriter
from tests.unit.documents.test_document_ingestion_service import (
    _create_pending_document,
    _write_pages,
)
from tests.unit.documents.test_pdf_blocks import _expected, _FakeEmbedder, _sample

HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"


def tsv(*paragraphs: str, conf: float = 92) -> str:
    """What Tesseract prints: one paragraph an argument, words apart by spaces."""
    return HEADER + "".join(
        f"5\t1\t{number}\t1\t{line}\t{at}\t0\t0\t9\t9\t{conf}\t{word}\n"
        for number, paragraph in enumerate(paragraphs, start=1)
        for line, text in enumerate(paragraph.split("\n"), start=1)
        for at, word in enumerate(text.split(" "), start=1)
    )


def fake_ocr(pages: dict[int, str | Exception], *, max_pages: int = 20) -> PdfOcr:
    """The real adapters over programs that "see" these pages."""

    def render(command, **_kwargs):
        Path(f"{command[-1]}.png").write_text(command[2])
        return CompletedProcess(command, 0, "", "")

    def recognize(command, **_kwargs):
        seen = pages.get(int(Path(command[1]).read_text()), HEADER)
        if isinstance(seen, Exception):
            raise seen
        return CompletedProcess(command, 0, seen, "")

    return PdfOcr(
        PopplerPdfPageRenderer(command_runner=render),
        TesseractImageOcr(command_runner=recognize),
        max_pages=max_pages,
        minimum_confidence=60,
    )


def _scan(tmp_path, *texts: str | None) -> Path:
    """A PDF whose pages without text stand for pictures."""
    path = tmp_path / "scan.pdf"
    _write_pages(path, [*texts])
    return path


# --- words and lines


@pytest.mark.parametrize(
    ("words", "text"),
    [
        ("员工 手 册 ， 第 二 版 。", "员工手册，第二版。"),
        ("合计 12 500 元", "合计 12 500 元"),
        ("A01 B02", "A01 B02"),
        ("“ 华东 ” 区", "“华东”区"),
        ("１２ ５００", "１２ ５００"),
        ("Travel policy 差旅", "Travel policy 差旅"),
    ],
)
def test_only_chinese_words_are_joined(tmp_path, words: str, text: str) -> None:
    ocr = TesseractImageOcr(
        command_runner=lambda *_a, **_k: CompletedProcess([], 0, tsv(words), "")
    )
    assert ocr.extract(tmp_path / "page.png").text == text


def test_lines_and_paragraphs_stay_apart_and_a_quote_mark_eats_nothing(
    tmp_path,
) -> None:
    printed = tsv('" 第一 行\n第二 行', "另 一段")
    ocr = TesseractImageOcr(
        command_runner=lambda *_a, **_k: CompletedProcess([], 0, printed, "")
    )
    assert ocr.extract(tmp_path / "page.png").text == '" 第一行\n第二行\n\n另一段'


# --- a PDF with pictures


def test_recognized_pages_take_the_way_of_the_other_pages(tmp_path) -> None:
    path = _scan(tmp_path, "First page", None, "Third page")
    ocr = fake_ocr({2: tsv("第一章 退货", "华东区 7 天 内 可退")})

    blocks, report = parse_pdf(path, ocr=ocr)

    assert [(b.kind, b.text, b.page, b.ocr) for b in blocks] == [
        ("paragraph", "First page", 1, False),
        ("heading", "第一章退货", 2, True),
        ("paragraph", "华东区 7 天内可退", 2, True),
        ("paragraph", "Third page", 3, False),
    ]
    assert [b.paragraph for b in blocks] == [1, 2, 3, 4]
    assert (report["ocr_pages"], report["empty_pages"]) == ([2], [])
    assert report["warnings"] == []


def test_pages_that_cannot_be_trusted_are_reported_as_unread(tmp_path) -> None:
    ocr = fake_ocr(
        {
            2: tsv("模糊 数字 88", conf=59.9),
            3: tsv("| — ."),
            4: TimeoutExpired("tesseract", 30),
            5: tsv("清楚 的 一页"),
            6: tsv("预算 之外"),
        },
        max_pages=4,
    )
    blocks, report = parse_pdf(
        _scan(tmp_path, "First page", None, None, None, None, None), ocr=ocr
    )

    assert [b.text for b in blocks] == ["First page", "清楚的一页"]
    assert (report["ocr_pages"], report["empty_pages"]) == ([5], [2, 3, 4, 6])
    assert report["warnings"] == [
        "pdf_ocr_low_confidence:2",
        "pdf_ocr_no_text:3",
        "ocr_timeout:4",
        "pdf_ocr_page_budget_exceeded:6",
    ]


def test_pages_after_the_twentieth_are_listed_as_unread(tmp_path) -> None:
    ocr = ingestion._pdf_ocr(get_settings())
    assert ocr.max_pages == 20
    ocr = fake_ocr({n: tsv(f"第 {n} 页") for n in range(1, 24)}, max_pages=20)

    _, report = parse_pdf(_scan(tmp_path, *[None] * 23), ocr=ocr)

    assert report["ocr_pages"] == [*range(1, 21)]
    assert report["empty_pages"] == [21, 22, 23]


def test_a_document_has_a_time_limit_too(tmp_path, monkeypatch) -> None:
    clock = iter([0.0, 1.0, pdf_ocr.MAX_OCR_SECONDS + 1.0, 999.0])
    monkeypatch.setattr(pdf_ocr.time, "monotonic", lambda: next(clock))
    ocr = fake_ocr({n: tsv("正文") for n in (1, 2, 3)})

    found = ocr.read(tmp_path / "scan.pdf", {1: 0, 2: 0, 3: 0})

    assert found.texts == {1: "正文"}
    assert found.unread == {"pdf_ocr_time_budget_exceeded": [2, 3]}


def test_the_time_limit_ends_long_before_a_document_counts_as_stranded() -> None:
    settings = get_settings()
    last_page = (
        settings.input_artifact_ocr_timeout_seconds
        + settings.input_artifact_pdf_render_timeout_seconds
    )
    assert (pdf_ocr.MAX_OCR_SECONDS + last_page) * 2 < (
        tasks.STRANDED_AFTER.total_seconds()
    )


def test_the_settings_reach_the_programs() -> None:
    settings = get_settings().model_copy(
        update={
            "input_artifact_ocr_languages": "eng",
            "input_artifact_ocr_timeout_seconds": 9,
            "input_artifact_pdf_render_timeout_seconds": 11,
            "input_artifact_pdf_render_max_side_pixels": 1234,
            "input_artifact_pdf_max_ocr_pages": 2,
            "input_artifact_ocr_minimum_confidence": 65.0,
        }
    )
    ocr = ingestion._pdf_ocr(settings)
    assert (ocr.engine._languages, ocr.engine._timeout_seconds) == ("eng", 9)
    assert ocr.renderer._timeout_seconds == 11
    assert ocr.renderer._max_side_pixels == 1234
    assert (ocr.max_pages, ocr.minimum_confidence) == (2, 65.0)


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (HEADER, "pdf_ocr_no_text"),
        (tsv("模糊", conf=10), "pdf_ocr_no_text"),
        (FileNotFoundError(), "pdf_ocr_incomplete"),
        (TimeoutExpired("tesseract", 30), "pdf_ocr_incomplete"),
    ],
)
def test_no_readable_page_is_no_document(tmp_path, page, reason: str) -> None:
    with pytest.raises(PdfTextError, match=reason):
        read_document_file(
            _scan(tmp_path, None),
            document_name="",
            as_blocks=True,
            ocr=fake_ocr({1: page}),
        )


def test_page_numbers_alone_are_no_text_to_fall_back_to(tmp_path) -> None:
    path = tmp_path / "stamped.pdf"
    writer = PdfWriter()
    for number in range(1, 5):
        page = tmp_path / "one.pdf"
        _write_pages(page, [f"Page {number}"])
        writer.append(page)
    # The line stands in the top margin, where a scanner prints it.
    for page in writer.pages:
        page.mediabox.top = 740
    with path.open("wb") as target:
        writer.write(target)

    with pytest.raises(PdfTextError, match="pdf_ocr_no_text"):
        read_document_file(path, document_name="", as_blocks=True, ocr=fake_ocr({}))
    seen = {n: tsv(f"第{n}条 正文 比 页码 长 得 多") for n in range(1, 5)}
    source = read_document_file(
        path, document_name="", as_blocks=True, ocr=fake_ocr(seen)
    )
    assert source.parse_report and source.parse_report.ocr_pages == [1, 2, 3, 4]


def _stamped(path: Path, *stamps: str) -> Path:
    """Scanned pages of the sample, each with a line of text over the picture."""
    writer = PdfWriter()
    for index, stamp in enumerate(stamps):
        page = writer.add_page(PdfReader(_sample("P4")).pages[1 + 2 * (index % 2)])
        if stamp:
            one = path.with_suffix(".stamp")
            _write_pages(one, [stamp])
            page.merge_page(PdfReader(BytesIO(one.read_bytes())).pages[0])
    writer.write(path)
    return path


STAMP = "Scanned by CamScanner"


def test_a_stamp_on_a_scan_does_not_hide_it(tmp_path) -> None:
    path = _stamped(tmp_path / "stamped.pdf", STAMP, "Box KQA 2026-12-31", STAMP)
    seen = tsv("危险 废物 转移 联单 接收 单位 苏南 绿源 环保 处置 有限 公司", STAMP)
    ocr = fake_ocr(
        {1: seen, 2: tsv("Box KQA 2026-12-31"), 3: tsv("模糊 " * 30 + "模糊", conf=9)}
    )

    blocks, report = parse_pdf(path, ocr=ocr)

    assert (report["ocr_pages"], report["empty_pages"]) == ([1], [2, 3])
    assert report["warnings"] == ["pdf_ocr_no_text:2", "pdf_ocr_low_confidence:3"]
    assert "危险废物转移联单" in blocks[0].text and blocks[0].ocr
    # What is text already stays, exact as it is.
    assert [(b.text, b.ocr) for b in blocks if b.page != 1] == [
        ("Box KQA 2026-12-31", False),
        (STAMP, False),
    ]


@pytest.mark.parametrize(
    ("seen", "reason"),
    [
        (tsv(STAMP), "pdf_ocr_no_text"),
        (TimeoutExpired("tesseract", 30), "ocr_timeout"),
    ],
)
def test_a_stamped_scan_nobody_can_read_keeps_only_its_stamp(
    tmp_path, seen, reason: str
) -> None:
    path = _stamped(tmp_path / "stamped.pdf", STAMP)
    blocks, report = parse_pdf(path, ocr=fake_ocr({1: seen}))
    assert [(block.text, block.ocr) for block in blocks] == [(STAMP, False)]
    assert (report["ocr_pages"], report["empty_pages"]) == ([], [1])
    assert report["warnings"] == [f"{reason}:1"]


NOTICE = ("Office closed 1 to 3 January, back on 4 January",)
SLIDES = ("Sales grew in the east", "Costs fell", "Hiring starts in May", "Thank you")


def _with_background(path: Path, *texts: str) -> Path:
    """Each page a line of text over a pale picture as large as the page."""
    writer = PdfWriter()
    for text in texts:
        background, one = BytesIO(), path.with_suffix(".text")
        Image.new("RGB", (612, 792), (232, 240, 250)).save(background, "PDF")
        page = writer.add_page(PdfReader(background).pages[0])
        _write_pages(one, [text])
        page.merge_page(PdfReader(BytesIO(one.read_bytes())).pages[0])
    writer.write(path)
    return path


@pytest.mark.parametrize("texts", [NOTICE, SLIDES], ids=["notice", "slides"])
def test_short_pages_with_a_background_picture_are_indexed(
    db_session, test_user, monkeypatch, tmp_path, texts: tuple[str, ...]
) -> None:
    path = _with_background(tmp_path / "short.pdf", *texts)
    ocr = fake_ocr({n: tsv(text) for n, text in enumerate(texts, start=1)})
    document = _index(db_session, test_user, monkeypatch, path, ocr)
    assert (document.status, document.content) == ("completed", "\n\n".join(texts))
    assert document.parse_report["ocr_pages"] == []
    assert document.parse_report["empty_pages"] == [*range(1, len(texts) + 1)]


def test_a_page_of_text_over_a_picture_is_not_recognized(tmp_path) -> None:
    path = _stamped(tmp_path / "letterhead.pdf", "Hotels and trains " * 4)
    blocks, report = parse_pdf(path, ocr=fake_ocr({1: tsv("错字 " * 99 + "错字")}))
    assert (report["ocr_pages"], report["empty_pages"]) == ([], [])
    assert not any(block.ocr for block in blocks)


# --- the programs, as run on untrusted files


def test_a_program_is_stopped_at_its_output_and_time_limits(monkeypatch) -> None:
    monkeypatch.setattr(child_process, "MAX_TOOL_OUTPUT_BYTES", 1000)
    python = [sys.executable, "-c"]
    assert run_tool([*python, "print('ok')"], timeout=30).stdout.strip() == "ok"
    with pytest.raises(ChildOutputError):
        run_tool([*python, "while True: print('x' * 100)"], timeout=30)
    begin = time.monotonic()
    with pytest.raises(TimeoutExpired):
        run_tool([*python, "import time; time.sleep(60)"], timeout=1)
    assert time.monotonic() - begin < 30


@pytest.mark.skipif(sys.platform != "linux", reason="no address-space limit there")
def test_a_program_is_stopped_at_its_memory_limit() -> None:
    # Waits first: the limit is set just after the program starts.
    code = "import time; time.sleep(1); bytearray(2 * 1024**3)"
    assert run_tool([sys.executable, "-c", code], timeout=30).returncode != 0


# --- ingestion


def _index(db, user, monkeypatch, path: Path, ocr: PdfOcr | None, *, on: bool = True):
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _FakeEmbedder)
    if ocr is not None:
        monkeypatch.setattr(ingestion, "_pdf_ocr", lambda _settings: ocr)
    document = _create_pending_document(db, user, path.stem)
    document.name, document.file_type = "联单.pdf", ".pdf"
    document.file_path = str(path)
    db.flush()
    process_document_chunks(
        db=db,
        document=document,
        settings=get_settings().model_copy(update={"rag_index_passage_v2": on}),
    )
    return document


def _found(db, document: Documents, question: str, policy) -> list[dict]:
    rows = search_keyword_chunks(
        db,
        TOKENIZERS[policy.keyword_tokenizer](question),
        [0.1] * 384,
        document.company_id,
        chunk_strategy=policy.chunk_strategies[0],
    )
    return [evidence_payload(_evidence(row, ())) for row in rows]


@pytest.mark.parametrize(
    "policy", [PASSAGE_RETRIEVAL_POLICY, PASSAGE_V2_RETRIEVAL_POLICY]
)
def test_a_scan_is_found_and_cited_as_recognized(
    db_session, test_user, monkeypatch, tmp_path, policy
) -> None:
    path = _scan(tmp_path, None, "Plain appendix")
    ocr = fake_ocr({1: tsv("危险 废 物 转移 联单", "接收 单位 ： 绿源 环保")})

    document = _index(db_session, test_user, monkeypatch, path, ocr)

    assert document.status == "completed"
    report = DocumentOut.model_validate(document).parse_report
    assert report is not None
    assert (report.ocr_pages, report.empty_pages) == ([1], [])
    (hit, *_) = _found(db_session, document, "危险废物转移联单", policy)
    source = CitationSource.model_validate(hit["source"])
    assert (source.page_number, source.ocr) == (1, True)
    plain = _found(db_session, document, "appendix", policy)
    assert [hit["source"].get("ocr") for hit in plain] == [None]


@pytest.mark.parametrize(
    ("page", "message"),
    [
        (HEADER, "扫描识别后没有可用文字"),
        (FileNotFoundError(), "扫描识别没有完成"),
    ],
)
def test_an_unreadable_scan_fails_with_a_reason_people_understand(
    db_session, test_user, monkeypatch, tmp_path, page, message: str
) -> None:
    path = _scan(tmp_path, None)
    with pytest.raises(PdfTextError):
        _index(db_session, test_user, monkeypatch, path, fake_ocr({1: page}))

    document = db_session.query(Documents).filter_by(name="联单.pdf").one()
    assert document.status == "failed"
    assert document.error_message.startswith(message)
    assert db_session.query(DocumentChunk).count() == 0


def _index_again(db, document: Documents, monkeypatch, ocr: PdfOcr, *, on=True):
    monkeypatch.setattr(ingestion, "_pdf_ocr", lambda _settings: ocr)
    document.status = "pending"
    db.commit()
    process_document_chunks(
        db=db,
        document=document,
        settings=get_settings().model_copy(update={"rag_index_passage_v2": on}),
    )
    db.refresh(document)


FIRST, SECOND = tsv("危险 废物 转移 联单"), tsv("第三方 环保 检测 报告")
TIMEOUT = TimeoutExpired("tesseract", 30)


@pytest.mark.parametrize(
    ("pages", "on"),
    [
        ({1: TIMEOUT, 2: TIMEOUT}, True),
        ({1: FIRST, 2: TIMEOUT}, True),
        ({1: FIRST, 2: SECOND}, False),
    ],
    ids=["all_time_out", "one_times_out", "switch_off"],
)
@pytest.mark.parametrize("first_page", [None, "Plain cover page"])
def test_a_scan_not_read_again_keeps_its_index(
    db_session, test_user, monkeypatch, tmp_path, first_page, pages, on: bool
) -> None:
    path = _scan(tmp_path, first_page, None, None)
    # Counted from the first scanned page, whether or not a cover comes before it.
    seen = {2: FIRST, 3: SECOND}
    if first_page is None:
        seen[1] = tsv("封面 目录")
    document = _index(db_session, test_user, monkeypatch, path, fake_ocr(seen))
    chunks = db_session.query(DocumentChunk.id, DocumentChunk.content)
    before = (sorted(chunks), document.content, document.parse_report)

    again = seen | {page + 1: text for page, text in pages.items()}
    _index_again(db_session, document, monkeypatch, fake_ocr(again), on=on)

    assert document.status == "completed"
    assert document.error_message.startswith("重建时扫描识别没有完成，仍在用原来的内容")
    assert (sorted(chunks), document.content, document.parse_report) == before
    for question in ("危险废物转移联单", "第三方环保检测报告"):
        assert _found(db_session, document, question, PASSAGE_V2_RETRIEVAL_POLICY)

    _index_again(db_session, document, monkeypatch, fake_ocr(seen))
    assert (document.status, document.error_message) == ("completed", None)


def test_nothing_is_recognized_without_the_switch(
    db_session, test_user, monkeypatch, tmp_path
) -> None:
    path = _scan(tmp_path, "First page", None)
    ocr = fake_ocr({2: tsv("第二 页")})
    document = _index(db_session, test_user, monkeypatch, path, ocr, on=False)
    assert document.content == "First page"
    assert document.parse_report["empty_pages"] == [2]


# --- the real programs, where they are installed (the worker image)

needs_programs = pytest.mark.skipif(
    not (shutil.which("tesseract") and shutil.which("pdftoppm")),
    reason="Tesseract and Poppler are only in the worker image",
)


@needs_programs
def test_the_scanned_pages_of_the_sample_are_read() -> None:
    expected = _expected("P4")
    blocks, report = parse_pdf(_sample("P4"), ocr=ingestion._pdf_ocr(get_settings()))

    assert (report["ocr_pages"], report["empty_pages"]) == (expected["ocr_pages"], [])
    for page, snippets in expected["ocr_expected_snippets"].items():
        text = render_blocks([b for b in blocks if b.page == int(page)])
        assert all(b.ocr for b in blocks if b.page == int(page))
        for snippet in snippets:
            assert "".join(snippet.split()) in "".join(text.split())


@needs_programs
def test_a_whole_scan_is_indexed(db_session, test_user, monkeypatch, tmp_path) -> None:
    writer = PdfWriter()
    for index in (1, 3):
        writer.add_page(PdfReader(_sample("P4")).pages[index])
    scan = tmp_path / "whole.pdf"
    writer.write(scan)

    document = _index(db_session, test_user, monkeypatch, scan, None)

    assert document.parse_report["ocr_pages"] == [1, 2]
    hits = _found(db_session, document, "SZ-ENV-2026-0921", PASSAGE_V2_RETRIEVAL_POLICY)
    assert hits[0]["source"]["ocr"] and hits[0]["page_number"] == 2


@needs_programs
def test_a_stamped_scan_is_read(tmp_path) -> None:
    path = _stamped(tmp_path / "stamped.pdf", STAMP, STAMP)
    blocks, report = parse_pdf(path, ocr=ingestion._pdf_ocr(get_settings()))
    text = "".join(render_blocks(blocks).split())
    assert (report["ocr_pages"], report["empty_pages"]) == ([1, 2], [])
    assert "JS-HW08-2026-0318" in text and "SZ-ENV-2026-0921" in text


@needs_programs
@pytest.mark.parametrize("texts", [NOTICE, SLIDES], ids=["notice", "slides"])
def test_short_pages_with_a_background_picture_stay_as_they_are(
    tmp_path, texts: tuple[str, ...]
) -> None:
    path = _with_background(tmp_path / "short.pdf", *texts)
    blocks, report = parse_pdf(path, ocr=ingestion._pdf_ocr(get_settings()))
    assert [block.text for block in blocks] == [*texts]
    assert report["ocr_pages"] == []


@needs_programs
def test_a_blank_page_has_no_text(tmp_path) -> None:
    ocr = ingestion._pdf_ocr(get_settings())
    with pytest.raises(PdfTextError, match="pdf_ocr_no_text"):
        parse_pdf(_scan(tmp_path, None), ocr=ocr)
