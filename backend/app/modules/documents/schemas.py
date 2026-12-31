from datetime import datetime
from typing import Annotated

from app.core.text import strip_invisible_if_str
from pydantic import BaseModel, BeforeValidator, Field, StringConstraints

_StripInvisible = BeforeValidator(strip_invisible_if_str)
NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# The widths of the documents table; the content limit is far above real use.
DocumentName = Annotated[str, Field(max_length=255), _StripInvisible]
DocumentSource = Annotated[str, Field(max_length=500), _StripInvisible]
DocumentContent = Annotated[NonBlankStr, Field(max_length=500_000), _StripInvisible]
DocumentMinViewRole = Annotated[str, Field(pattern="^(any|admin|owner)$")]


class DocumentCreate(BaseModel):
    name: DocumentName
    content: DocumentContent
    source: DocumentSource
    min_view_role: DocumentMinViewRole = "any"


class DocumentUpdate(BaseModel):
    name: DocumentName
    content: DocumentContent
    source: DocumentSource
    min_view_role: DocumentMinViewRole = "any"


class ParseReport(BaseModel):
    """documents.parse_report: how a PDF was read, and which pages held no text."""

    model_config = {"from_attributes": True}

    # pdfplumber, pypdf, or pypdf_fallback when pdfplumber failed.
    parser: str
    parser_version: str
    pages: int
    # Also pages whose picture could not be read, though a stamp on them is text.
    empty_pages: list[int] = []
    # Pages that are pictures, whose text was recognized; it may have wrong digits.
    ocr_pages: list[int] = []
    tables: int | None = None
    # Why the fallback was needed, as a PdfTextError reason; or, with pdfplumber,
    # "pdf_columns_unclear:2,5" for the pages whose text pypdf read instead (where
    # pypdf finds none, the lines stay as pdfplumber read them, maybe out of order);
    # or why recognition left pages in empty_pages: "pdf_ocr_low_confidence:4".
    warnings: list[str] = []


class DocumentOut(BaseModel):
    id: int
    company_id: int | None = None
    uploaded_by_user_id: int
    name: str
    content: str | None = None
    source: str
    file_type: str | None = None
    file_size: int | None = None
    sha256: str | None = None
    status: str = "completed"
    error_message: str | None = None
    parse_report: ParseReport | None = None
    min_view_role: DocumentMinViewRole = "any"
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}
