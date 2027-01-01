"""Generate P1-P4 PDF format samples from HTML sources using headless Chrome + Pillow + pypdf.

Uses static open-source Noto Sans SC Regular TrueType font (SIL OFL 1.1) so Chromium
embeds a compact Type0 CIDFont subset (each PDF <= 300KB), and normalizes Kangxi
radical codepoints in ToUnicode CMaps to standard CJK Unified Ideographs.

Run from repo root:
    .venv/Scripts/python.exe backend/tests/fixtures/evaluation_rag_formats/sources/generate_pdfs.py
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter

SOURCES_DIR = Path(__file__).resolve().parent
SAMPLES_DIR = SOURCES_DIR.parent / "samples"
STATIC_NOTO_URL = (
    "https://raw.githubusercontent.com/jsntn/webfonts/master/NotoSansSC-Regular.ttf"
)

WORKSHOPS = ("冲压一车间", "精密机加车间", "伺服装配车间", "总装测试车间")
MODELS = ("TS-CNC-400", "QM-SRV-820", "CM-VLV-310", "TS-PLC-650", "QM-ROB-900")
CYCLES = ("每30天", "每45天", "每60天", "每90天")
ENGINEERS = ("林建华", "赵敏杰", "陈志强", "王雪梅", "周国栋", "孙丽萍")


def build_p2_equipment_rows() -> list[tuple[str, str, str, str, str, str, str]]:
    """Deterministic 60-row industrial equipment ledger with intentional empty cells."""
    rows: list[tuple[str, str, str, str, str, str, str]] = []
    for idx in range(1, 61):
        eq_id = f"XC-EQ-{idx:03d}"
        workshop = WORKSHOPS[(idx - 1) % len(WORKSHOPS)]
        model = MODELS[(idx - 1) % len(MODELS)]
        cycle = CYCLES[(idx - 1) % len(CYCLES)]
        budget = f"{12.5 + idx * 0.8:.1f}"
        # Every 6th unit is newly commissioned -> intentionally blank last overhaul date.
        if idx % 6 == 0:
            last_overhaul = ""
        else:
            month = ((idx - 1) % 12) + 1
            day = ((idx * 3) % 25) + 1
            last_overhaul = f"2025-{month:02d}-{day:02d}"
        engineer = ENGINEERS[(idx - 1) % len(ENGINEERS)]
        rows.append((eq_id, workshop, model, cycle, budget, last_overhaul, engineer))
    return rows


def materialize_p2_html() -> Path:
    """Fill the 60 rows into P2_bordered_tables.html if placeholder is present."""
    p2_html = SOURCES_DIR / "P2_bordered_tables.html"
    text = p2_html.read_text(encoding="utf-8")
    placeholder = "<!-- EQUIP_ROWS_PLACEHOLDER -->"
    if placeholder in text:
        row_html = "\n".join(
            f"      <tr><td>{r[0]}</td><td>{r[1]}</td><td>{r[2]}</td>"
            f"<td>{r[3]}</td><td>{r[4]}</td><td>{r[5]}</td><td>{r[6]}</td></tr>"
            for r in build_p2_equipment_rows()
        )
        p2_html.write_text(
            text.replace(placeholder, row_html), encoding="utf-8", newline="\n"
        )
    return p2_html


def find_chrome() -> str:
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    raise RuntimeError("No headless Chrome/Chromium/Edge binary found")


def resolve_static_noto_ttf() -> Path:
    """Return a local static NotoSansSC-Regular.ttf path, downloading to temp if needed."""
    env_path = os.getenv("NOTO_SANS_SC_TTF")
    if env_path and Path(env_path).is_file():
        return Path(env_path)
    cached = Path(tempfile.gettempdir()) / "NotoSansSC-Regular.ttf"
    if not cached.is_file():
        urllib.request.urlretrieve(STATIC_NOTO_URL, cached)
    return cached


def normalize_tounicode_pdf(pdf_path: Path) -> None:
    """Replace Kangxi radical codepoints (U+2F00..U+2FDF) in PDF ToUnicode CMaps."""
    reader = PdfReader(pdf_path)
    writer = PdfWriter()
    writer.append(reader)

    def _fix_pair(match: re.Match[str]) -> str:
        src, dst_hex = match.group(1), match.group(2)
        code = int(dst_hex, 16)
        if code == 0x0001:
            return f"{src} <0020>"
        if 0x2F00 <= code <= 0x2FDF:
            std = unicodedata.normalize("NFKC", chr(code))
            if len(std) == 1:
                return f"{src} <{ord(std):04X}>"
        return match.group(0)

    for obj in writer._objects:
        if obj is None:
            continue
        raw = obj.get_object() if hasattr(obj, "get_object") else obj
        if not hasattr(raw, "get_data"):
            continue
        try:
            data = raw.get_data()
        except (KeyError, NotImplementedError, ValueError):
            continue
        if b"begincmap" in data and b"beginbfchar" in data:
            text = data.decode("latin-1")
            fixed = re.sub(r"(<[0-9A-Fa-f]{4}>)\s+<([0-9A-Fa-f]{4})>", _fix_pair, text)
            if fixed != text:
                raw.set_data(fixed.encode("latin-1"))
    for page in writer.pages:
        page.compress_content_streams()
    writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    with pdf_path.open("wb") as fh:
        writer.write(fh)


def print_html_to_pdf(
    chrome: str, html_path: Path, pdf_path: Path, noto_ttf: Path
) -> None:
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    html = html_path.read_text(encoding="utf-8")
    face = (
        '@font-face { font-family: "NotoSansSCStatic"; '
        f'src: url("{noto_ttf.as_uri()}") format("truetype"); '
        "font-weight: 100 900; }"
    )
    rendered_html = html.replace("<style>", f"<style>\n    {face}").replace(
        '"Noto Sans SC"', '"NotoSansSCStatic"'
    )
    with tempfile.TemporaryDirectory() as tmp:
        tmp_html = Path(tmp) / html_path.name
        tmp_html.write_text(rendered_html, encoding="utf-8")
        cmd = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--no-pdf-header-footer",
            f"--print-to-pdf={pdf_path.resolve()}",
            tmp_html.resolve().as_uri(),
        ]
        subprocess.run(cmd, check=True, capture_output=True)
    normalize_tounicode_pdf(pdf_path)


def render_scanned_page_pdf(title: str, lines: list[str], font_path: Path) -> bytes:
    """Render a crisp A4-proportioned scanned image page (no text layer) as PDF bytes."""
    width, height = 1000, 1414
    img = Image.new("L", (width, height), color=250)
    draw = ImageDraw.Draw(img)
    title_font = ImageFont.truetype(str(font_path), 32)
    body_font = ImageFont.truetype(str(font_path), 22)
    draw.rectangle((48, 48, width - 48, height - 48), outline=180, width=2)
    draw.text((80, 90), title, fill=20, font=title_font)
    y = 170
    for line in lines:
        draw.text((80, y), line, fill=35, font=body_font)
        y += 44
    buf = io.BytesIO()
    img.save(buf, format="PDF", resolution=120.0)
    return buf.getvalue()


def main() -> None:
    chrome = find_chrome()
    noto_ttf = resolve_static_noto_ttf()
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)

    materialize_p2_html()

    for stem in ("P1_policy_hierarchy", "P2_bordered_tables", "P3_borderless_twocol"):
        out_pdf = SAMPLES_DIR / f"{stem}.pdf"
        print_html_to_pdf(chrome, SOURCES_DIR / f"{stem}.html", out_pdf, noto_ttf)
        reader = PdfReader(out_pdf)
        size_kb = out_pdf.stat().st_size / 1024
        print(f"{out_pdf.name}: {len(reader.pages)} pages, {size_kb:.1f} KB")
        assert size_kb <= 300, f"{out_pdf.name} exceeds 300KB ({size_kb:.1f} KB)"

    # Build P4: 5 pages, pages 2 and 4 are pure scanned images (no text layer).
    with tempfile.TemporaryDirectory() as tmp:
        text_pdf = Path(tmp) / "p4_text.pdf"
        print_html_to_pdf(
            chrome, SOURCES_DIR / "P4_mixed_scanned.html", text_pdf, noto_ttf
        )
        text_reader = PdfReader(text_pdf)
        assert len(text_reader.pages) == 3, (
            f"Expected 3 text pages for P4, got {len(text_reader.pages)}"
        )

        scan_p2 = PdfReader(
            io.BytesIO(
                render_scanned_page_pdf(
                    "二、危废转运联单扫描件（第2页）",
                    [
                        "联单编号：JS-HW08-2026-0318",
                        "移出单位：星辰智造科技有限公司苏州主厂区",
                        "接收单位：苏南绿源环保处置有限公司",
                        "危废类别：HW08 废矿物油与含矿物油废物",
                        "本次转运重量：4.85 吨，处置方式：焚烧与再生利用",
                        "转运日期：2026年3月18日，现场复核人：刘海涛",
                    ],
                    noto_ttf,
                )
            )
        ).pages[0]

        scan_p4 = PdfReader(
            io.BytesIO(
                render_scanned_page_pdf(
                    "四、第三方环保检测报告扫描件（第4页）",
                    [
                        "检测报告编号：SZ-ENV-2026-0921",
                        "采样点位：苏州主厂区涂装车间废气总排口 DA002",
                        "检测项目：非甲烷总烃 13.8 毫克/立方米（限值 60）",
                        "检测项目：颗粒物 4.6 毫克/立方米（限值 20）",
                        "综合判定：本次抽检全部项目符合国家及地方排放标准",
                        "签发日期：2026年3月25日，检测机构：华东环境监测中心",
                    ],
                    noto_ttf,
                )
            )
        ).pages[0]

        writer = PdfWriter()
        writer.add_page(text_reader.pages[0])  # Page 1 (text)
        writer.add_page(scan_p2)  # Page 2 (image)
        writer.add_page(text_reader.pages[1])  # Page 3 (text)
        writer.add_page(scan_p4)  # Page 4 (image)
        writer.add_page(text_reader.pages[2])  # Page 5 (text)

        p4_out = SAMPLES_DIR / "P4_mixed_scanned.pdf"
        with p4_out.open("wb") as fh:
            writer.write(fh)

        verify = PdfReader(p4_out)
        size_kb = p4_out.stat().st_size / 1024
        empty_pages = [
            i + 1
            for i, p in enumerate(verify.pages)
            if not (p.extract_text() or "").strip()
        ]
        print(
            f"{p4_out.name}: {len(verify.pages)} pages, {size_kb:.1f} KB, "
            f"empty_pages={empty_pages}"
        )
        assert len(verify.pages) == 5
        assert empty_pages == [2, 4]
        assert size_kb <= 300, f"{p4_out.name} exceeds 300KB ({size_kb:.1f} KB)"


if __name__ == "__main__":
    main()
