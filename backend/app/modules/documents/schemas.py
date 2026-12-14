from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# The widths of the documents table; the content limit is far above real use.
DocumentName = Annotated[str, Field(max_length=255)]
DocumentSource = Annotated[str, Field(max_length=500)]
DocumentContent = Annotated[NonBlankStr, Field(max_length=500_000)]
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
    min_view_role: DocumentMinViewRole = "any"
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}
