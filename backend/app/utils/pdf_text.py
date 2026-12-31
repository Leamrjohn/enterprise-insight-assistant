"""Bounded PDF text-layer extraction shared by document import, chunking and parsing."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from typing import Any, BinaryIO

PDF_MAGIC = b"%PDF-"
PDF_MAX_PAGES = 500
PDF_MAX_EXTRACTED_CHARS = 10_000_000
PDF_EXTRACT_TIMEOUT_SECONDS = 60
# A page with fewer letters holds a title, or what a scanner or a stamp printed on it.
MIN_PAGE_LETTERS = 50
# Separates pages in the child process's output, as pdftotext does.
PAGE_BREAK = "\f"

_KNOWN_ERROR_CODES = frozenset(
    {
        "pdf_magic_invalid",
        "pdf_encrypted",
        "pdf_page_budget_exceeded",
        "pdf_text_budget_exceeded",
        "pdf_structure_invalid",
        "parser_dependency_unavailable",
    }
)


class PdfTextError(ValueError):
    """PDF text extraction failed with a stable machine-readable reason code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def letter_count(text: str) -> int:
    """Letters and Chinese characters; page numbers and dates say nothing."""
    return sum(char.isalpha() for char in text)


def is_pdf_file_header(file_path: Path) -> bool:
    """Return True when the file starts with the PDF magic header."""
    with file_path.open("rb") as source:
        return source.read(len(PDF_MAGIC)) == PDF_MAGIC


def open_pdf(source: BinaryIO, *, max_pages: int = PDF_MAX_PAGES) -> tuple[Any, str]:
    """Open a PDF stream in strict mode and enforce magic, encryption and page limits."""
    if source.read(len(PDF_MAGIC)) != PDF_MAGIC:
        raise PdfTextError("pdf_magic_invalid")
    source.seek(0)
    try:
        from pypdf import PdfReader
        from pypdf import __version__ as pypdf_version
        from pypdf.errors import DependencyError, PyPdfError
    except ImportError as exc:
        raise PdfTextError("parser_dependency_unavailable") from exc

    try:
        reader = PdfReader(source, strict=True)
        if reader.is_encrypted:
            raise PdfTextError("pdf_encrypted")
        if len(reader.pages) > max_pages:
            raise PdfTextError("pdf_page_budget_exceeded")
    except PdfTextError:
        raise
    # Neither DependencyError (e.g. Brotli) nor NotImplementedError is a PyPdfError.
    except DependencyError as exc:
        raise PdfTextError("parser_dependency_unavailable") from exc
    # PyPdfError also covers LimitReachedError, raised for resource-exhaustion PDFs.
    except (PyPdfError, NotImplementedError, OSError, ValueError) as exc:
        raise PdfTextError("pdf_structure_invalid") from exc
    return reader, pypdf_version


def extract_page_text(page: Any) -> str:
    """Extract one page's text layer, mapping pypdf errors to stable PdfTextError codes."""
    try:
        from pypdf.errors import DependencyError, PyPdfError
    except ImportError as exc:
        raise PdfTextError("parser_dependency_unavailable") from exc

    try:
        return page.extract_text() or ""
    except DependencyError as exc:
        raise PdfTextError("parser_dependency_unavailable") from exc
    except (PyPdfError, NotImplementedError, OSError, ValueError) as exc:
        raise PdfTextError("pdf_structure_invalid") from exc


def extract_pdf_pages_text(
    file_path: Path,
    *,
    max_pages: int = PDF_MAX_PAGES,
    max_chars: int = PDF_MAX_EXTRACTED_CHARS,
) -> list[str]:
    """Extract every PDF page's text layer in-process; a page without text is ""."""
    with file_path.open("rb") as source:
        reader, _ = open_pdf(source, max_pages=max_pages)
        if not reader.pages:
            raise PdfTextError("pdf_structure_invalid")
        pages: list[str] = []
        total_chars = 0
        for page in reader.pages:
            text = extract_page_text(page)
            if not text.strip():
                pages.append("")
                continue
            added = len(text) + (2 if total_chars else 0)
            total_chars += added
            if total_chars > max_chars:
                raise PdfTextError("pdf_text_budget_exceeded")
            pages.append(text.replace(PAGE_BREAK, "\n"))
    return pages


def run_pdf_child(script: Path, file_path: Path, *, timeout_seconds: float) -> str:
    """What the script prints about the PDF, from an isolated process with a time limit."""
    try:
        completed = subprocess.run(
            [sys.executable, "-I", str(script.resolve()), str(file_path)],
            capture_output=True,
            check=False,
            text=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise PdfTextError("pdf_timeout") from exc

    if completed.returncode != 0:
        stderr_text = completed.stderr.decode("utf-8", errors="replace")
        lines = [line.strip() for line in stderr_text.splitlines() if line.strip()]
        reason = lines[-1] if lines else "pdf_structure_invalid"
        if reason not in _KNOWN_ERROR_CODES:
            reason = "pdf_structure_invalid"
        raise PdfTextError(reason)

    try:
        return completed.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise PdfTextError("pdf_structure_invalid") from exc


def extract_pdf_text(
    file_path: Path,
    *,
    timeout_seconds: float = PDF_EXTRACT_TIMEOUT_SECONDS,
) -> str:
    """The text of every non-empty PDF page, joined by blank lines."""
    pages = extract_pdf_pages(file_path, timeout_seconds=timeout_seconds)
    return "\n\n".join(page for page in pages if page)


def extract_pdf_pages(
    file_path: Path,
    *,
    timeout_seconds: float = PDF_EXTRACT_TIMEOUT_SECONDS,
) -> list[str]:
    """Extract each page's text in an isolated subprocess with a hard timeout.

    Pages without text stay in the list as "", so index + 1 is the page number.
    """
    from app.utils.document_chunk import _BINARY_CONTROL_RE

    text = run_pdf_child(Path(__file__), file_path, timeout_seconds=timeout_seconds)
    if _BINARY_CONTROL_RE.search(text):
        raise PdfTextError("pdf_binary_control_chars")
    if not text.strip():
        raise PdfTextError("pdf_no_text")
    return text.split(PAGE_BREAK)


def _main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.flush()
        sys.stderr.buffer.write(b"pdf_structure_invalid\n")
        return 1
    try:
        text = PAGE_BREAK.join(extract_pdf_pages_text(Path(argv[1])))
    except PdfTextError as exc:
        sys.stderr.flush()
        sys.stderr.buffer.write(f"{exc.reason}\n".encode())
        return 1
    except Exception:  # noqa: BLE001 - Map any unexpected child error to a safe code.
        sys.stderr.flush()
        sys.stderr.buffer.write(b"pdf_structure_invalid\n")
        return 1
    sys.stdout.buffer.write(text.encode("utf-8"))
    return 0


if __name__ == "__main__":
    # The parent keeps all this process prints, and only the last line has a use.
    logging.disable()
    raise SystemExit(_main(sys.argv))
