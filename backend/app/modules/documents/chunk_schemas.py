from datetime import datetime

from pydantic import BaseModel, ConfigDict


class ChunkOut(BaseModel):
    id: int
    document_id: int
    chunk_index: int
    content: str
    token_count: int
    page_number: int | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class ChunkTableRows(BaseModel):
    """Which data rows of which table of the document a chunk holds, one-based."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    table: int
    row_start: int
    row_end: int
    caption: str = ""


class ChunkMeta(BaseModel):
    """document_chunks.meta: where a chunk is from; only for display and parents."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    page_end: int | None = None
    heading_path: list[str] = []
    block_types: list[str] = []
    tables: list[ChunkTableRows] = []
    ocr: bool = False
    # chunk_index of its section_v1 parent in the same document.
    parent_index: int | None = None
