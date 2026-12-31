"""Read the pages of a PDF that are pictures, with the worker's own Poppler and Tesseract."""

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.text import strip_invisible_chars
from app.utils.image_ocr import ImageOcrError, TesseractImageOcr
from app.utils.pdf_render import PdfPageRenderError, PopplerPdfPageRenderer

# The worker runs one task at a time, so analyses wait for this; a page takes 1 to
# 8 seconds.  With the other steps it stays well under tasks.STRANDED_AFTER.
MAX_OCR_SECONDS = 180

# A picture has at least this many times the characters of a stamp on it.
_MIN_GAIN = 1.5

NO_TEXT = "pdf_ocr_no_text"
LOW_CONFIDENCE = "pdf_ocr_low_confidence"
PAGE_BUDGET = "pdf_ocr_page_budget_exceeded"
TIME_BUDGET = "pdf_ocr_time_budget_exceeded"


def character_count(text: str) -> int:
    return sum(char.isalnum() for char in text)


@dataclass(frozen=True)
class OcrPages:
    texts: dict[int, str] = field(default_factory=dict)
    # Reason code -> the pages it left unread.
    unread: dict[str, list[int]] = field(default_factory=dict)


@dataclass(frozen=True)
class PdfOcr:
    renderer: PopplerPdfPageRenderer
    engine: TesseractImageOcr
    max_pages: int
    minimum_confidence: float

    def read(self, file_path: Path, pages: Mapping[int, int]) -> OcrPages:
        """The text of these pages; one that fails is reported, not raised.

        ``pages`` has the letters and digits each page number already has as text.
        """
        found = OcrPages()
        deadline = time.monotonic() + MAX_OCR_SECONDS
        with TemporaryDirectory(prefix="pdf-ocr-") as directory:
            image = Path(directory) / "page.png"
            for index, (page, printed) in enumerate(pages.items()):
                if index >= self.max_pages:
                    reason = PAGE_BUDGET
                elif time.monotonic() >= deadline:
                    reason = TIME_BUDGET
                else:
                    try:
                        text = self._page(file_path, page, image, printed)
                    except (ImageOcrError, PdfPageRenderError) as exc:
                        reason = exc.error_code
                    else:
                        found.texts[page] = text
                        continue
                found.unread.setdefault(reason, []).append(page)
        return found

    def _page(self, file_path: Path, page: int, image: Path, printed: int) -> str:
        try:
            self.renderer.render_page(file_path, page, image)
            result = self.engine.extract(image)
        finally:
            image.unlink(missing_ok=True)
        text = strip_invisible_chars(result.text).strip()
        # Specks and table borders come out as punctuation.  Little more than the text
        # the page already has is that text again, which is exact as it is.
        if character_count(text) <= printed * _MIN_GAIN:
            raise ImageOcrError(NO_TEXT)
        confidence = result.mean_confidence
        if confidence is None or confidence < self.minimum_confidence:
            raise ImageOcrError(LOW_CONFIDENCE)
        return text
