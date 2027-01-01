"""Local, bounded Tesseract OCR adapter for already-inspected images."""

import csv
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess, TimeoutExpired

from app.utils.child_process import ChildOutputError, run_tool


@dataclass(frozen=True, slots=True)
class ImageOcrResult:
    text: str
    mean_confidence: float | None


class ImageOcrError(RuntimeError):
    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


class TesseractImageOcr:
    """Use Tesseract TSV output so confidence is retained with extracted text."""

    def __init__(
        self,
        *,
        languages: str = "chi_sim+eng",
        timeout_seconds: int = 30,
        command_runner: Callable[..., CompletedProcess[str]] = run_tool,
    ) -> None:
        if not languages.strip() or timeout_seconds <= 0:
            raise ValueError("OCR configuration is invalid")
        self._languages = languages
        self._timeout_seconds = timeout_seconds
        self._command_runner = command_runner

    def extract(self, image_path: Path) -> ImageOcrResult:
        try:
            completed = self._command_runner(
                [
                    "tesseract",
                    str(image_path),
                    "stdout",
                    "-l",
                    self._languages,
                    "--oem",
                    "1",
                    "--psm",
                    "3",
                    "tsv",
                ],
                timeout=self._timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise ImageOcrError("ocr_engine_unavailable") from exc
        except TimeoutExpired as exc:
            raise ImageOcrError("ocr_timeout") from exc
        except OSError as exc:
            raise ImageOcrError("ocr_engine_unavailable") from exc
        except (CalledProcessError, ChildOutputError) as exc:
            raise ImageOcrError("ocr_engine_failed") from exc
        if completed.returncode != 0:
            raise ImageOcrError("ocr_engine_failed")
        return _parse_tesseract_tsv(completed.stdout)


# Chinese characters and punctuation, without full-width letters and digits.
_CHINESE = re.compile(
    "[\u2e80-\ufeff\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uffef"
    "\U00020000-\U0003ffff“”‘’—…·]"
)


def _join_words(first: str, second: str) -> str:
    """Tesseract splits Chinese anywhere: "员工 手册" is one word, "12 500" is two."""
    glued = _CHINESE.match(first[-1]) and _CHINESE.match(second[0])
    return first + ("" if glued else " ") + second


def _parse_tesseract_tsv(tsv: str) -> ImageOcrResult:
    """Lines as on the page, with a blank line between paragraphs."""
    # shortcut: a word broken over two lines stays broken, and the columns of a
    # table are read as the engine orders them; use the boxes if scans need more.
    lines: dict[tuple[str | None, ...], str] = {}
    confidences: list[float] = []
    # A word may be a lone quotation mark, which opens no quoted field here.
    for row in csv.DictReader(tsv.split("\n"), delimiter="\t", quoting=csv.QUOTE_NONE):
        word = (row.get("text") or "").strip()
        if not word:
            continue
        try:
            confidence = float(row.get("conf") or "-1")
        except ValueError:
            confidence = -1
        line = (row.get("block_num"), row.get("par_num"), row.get("line_num"))
        lines[line] = _join_words(lines[line], word) if line in lines else word
        if confidence >= 0:
            confidences.append(confidence)
    paragraphs: dict[tuple[str | None, ...], list[str]] = {}
    for line, text in lines.items():
        paragraphs.setdefault(line[:2], []).append(text)
    return ImageOcrResult(
        text="\n\n".join("\n".join(texts) for texts in paragraphs.values()),
        mean_confidence=(sum(confidences) / len(confidences) if confidences else None),
    )
