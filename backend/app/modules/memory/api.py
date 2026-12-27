"""Review memories: people decide what happens to a memory, never its content."""

from datetime import datetime
from typing import Literal

from app.core.settings import get_settings
from app.db.session import get_db
from app.modules.memory.core_blocks import (
    CoreMemoryError,
    clear_core_memory_block_direct,
    get_core_memory_block,
    list_core_memory_blocks,
    replace_core_memory_block_direct,
)
from app.modules.memory.glossary import (
    GlossaryError,
    GlossaryTerm,
    approve_term,
    create_draft,
    retire_term,
)
from app.modules.memory.models import AnalysisMemory, MemoryAuditEvent
from app.modules.memory.service import (
    MemoryReview,
    MemoryTransitionError,
    flag_memory,
    memories_with_visible_sources,
    review_memory,
    without_review_text,
)
from app.modules.organizations.access import (
    CurrentCompanyContext,
    get_current_company_context,
    require_admin,
)
from app.modules.reviews.service import readable_tasks
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from sqlalchemy.orm import Session

router = APIRouter()

MODEL_SUSPICION_TEXT = "模型认为这条记忆可能与新的证据矛盾，请对照来源报告核对。"


class MemoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    source_task_id: int
    layer: str
    status: str
    content: dict
    confidence: float
    importance: float
    use_count: int
    last_used_at: datetime | None
    expires_at: datetime | None
    superseded_by_id: int | None
    created_at: datetime

    @field_validator("content")
    @classmethod
    def hide_review_text(cls, content: dict) -> dict:
        return without_review_text(content)


class MemoryAuditOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    original_memory_id: int
    action: str
    actor_kind: str
    actor_user_id: int | None
    reason: str | None
    details: dict
    created_at: datetime

    @field_validator("reason")
    @classmethod
    def hide_model_reason(cls, reason: str | None, info: ValidationInfo) -> str | None:
        """The review model wrote it after reading documents this reader may not."""
        return MODEL_SUSPICION_TEXT if info.data["actor_kind"] == "model" else reason


class FlagRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class ReviewRequest(BaseModel):
    decision: Literal["restore", "revoke", "replace"]
    reason: str = Field(min_length=1, max_length=500)
    replacement_memory_id: int | None = None


class CoreMemoryBlockOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    block_key: str
    content: str
    version: int
    updated_by: int | None
    created_at: datetime
    updated_at: datetime


class CoreMemoryBlockPatch(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class CoreMemoryBlockDeleteOut(BaseModel):
    deleted: bool
    block_key: str


def _is_admin(context: CurrentCompanyContext) -> bool:
    return context.role in {"owner", "admin"}


def _sources_visible(
    db: Session, memories: list[AnalysisMemory], context: CurrentCompanyContext
) -> list[AnalysisMemory]:
    """R4 M6: content derived from documents the caller cannot see stays hidden.

    A colleague's memory names only the documents its report cited, and a column
    name in it is the model's own words: check all that its task read.
    """
    memories = memories_with_visible_sources(
        db, company_id=context.company.id, user_id=context.user.id, memories=memories
    )
    others = {m.source_task_id for m in memories if m.user_id != context.user.id}
    readable = readable_tasks(
        db, company_id=context.company.id, user_id=context.user.id, task_ids=others
    )
    return [
        m
        for m in memories
        if m.user_id == context.user.id or m.source_task_id in readable
    ]


def _visible_memory(
    db: Session, memory_id: int, context: CurrentCompanyContext
) -> AnalysisMemory:
    """Another company's memory, a colleague's memory and a memory whose sources
    the caller may not see all look like not found."""
    memory = db.get(AnalysisMemory, memory_id)
    if (
        memory is None
        or memory.company_id != context.company.id
        or (not _is_admin(context) and memory.user_id != context.user.id)
        or not _sources_visible(db, [memory], context)
    ):
        raise HTTPException(status_code=404, detail="memory not found")
    return memory


# --- P3-2: user-scoped core memory blocks (owner-only, cross-tenant/user 404)


class CoreMemoryStatusOut(BaseModel):
    # Only "enforce" feeds the saved blocks to the Planner; off and shadow do not.
    used_for_analysis: bool


@router.get("/memories/core-blocks/status", response_model=CoreMemoryStatusOut)
def core_blocks_status(
    context: CurrentCompanyContext = Depends(get_current_company_context),
):
    # Describes new tasks: a task keeps the mode frozen when it was created.
    # Declared before "/{block_key}" so "status" is not read as a block key.
    return CoreMemoryStatusOut(
        used_for_analysis=get_settings().memory_core_blocks_mode == "enforce"
    )


@router.get("/memories/core-blocks", response_model=list[CoreMemoryBlockOut])
def list_my_core_blocks(
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    return list_core_memory_blocks(
        db, company_id=context.company.id, user_id=context.user.id
    )


@router.get("/memories/core-blocks/{block_key}", response_model=CoreMemoryBlockOut)
def get_my_core_block(
    block_key: str,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    try:
        block = get_core_memory_block(
            db,
            company_id=context.company.id,
            user_id=context.user.id,
            block_key=block_key,
        )
    except CoreMemoryError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    if block is None:
        raise HTTPException(status_code=404, detail="core memory block not found")
    return block


@router.patch("/memories/core-blocks/{block_key}", response_model=CoreMemoryBlockOut)
def patch_my_core_block(
    block_key: str,
    request: CoreMemoryBlockPatch,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    try:
        block, _audit = replace_core_memory_block_direct(
            db,
            company_id=context.company.id,
            user_id=context.user.id,
            block_key=block_key,
            content=request.content,
        )
    except CoreMemoryError as error:
        status = 404 if error.code == "core_memory_invalid_block" else 422
        raise HTTPException(status_code=status, detail=error.code) from error
    db.commit()
    db.refresh(block)
    return block


@router.delete(
    "/memories/core-blocks/{block_key}", response_model=CoreMemoryBlockDeleteOut
)
def delete_my_core_block(
    block_key: str,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    try:
        deleted, _audit = clear_core_memory_block_direct(
            db,
            company_id=context.company.id,
            user_id=context.user.id,
            block_key=block_key,
        )
    except CoreMemoryError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    if not deleted:
        raise HTTPException(status_code=404, detail="core memory block not found")
    db.commit()
    return CoreMemoryBlockDeleteOut(deleted=True, block_key=block_key)


@router.get("/memories", response_model=list[MemoryOut])
def list_memories(
    status: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=50, ge=1, le=200),
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    query = db.query(AnalysisMemory).filter(
        AnalysisMemory.company_id == context.company.id
    )
    if not _is_admin(context):
        query = query.filter(AnalysisMemory.user_id == context.user.id)
    if status is not None:
        query = query.filter(AnalysisMemory.status == status)
    # shortcut: hidden rows count against limit, so a page can come back short; fine at today's volumes, page by id once M4 lands.
    return _sources_visible(
        db, query.order_by(AnalysisMemory.id.desc()).limit(limit).all(), context
    )


@router.get("/memories/{memory_id}/audit", response_model=list[MemoryAuditOut])
def list_memory_audit(
    memory_id: int,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    memory = _visible_memory(db, memory_id, context)
    return (
        db.query(MemoryAuditEvent)
        .filter(
            MemoryAuditEvent.company_id == context.company.id,
            MemoryAuditEvent.original_memory_id == memory.id,
        )
        .order_by(MemoryAuditEvent.id)
        .all()
    )


@router.post("/memories/{memory_id}/flag", response_model=MemoryOut)
def flag(
    memory_id: int,
    request: FlagRequest,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    memory = _visible_memory(db, memory_id, context)
    try:
        flag_memory(
            db,
            memory,
            actor_kind="user",
            actor_user_id=context.user.id,
            reason=request.reason,
        )
    except MemoryTransitionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    db.commit()
    return memory


@router.post("/memories/{memory_id}/review", response_model=MemoryOut)
def review(
    memory_id: int,
    request: ReviewRequest,
    app_request: Request,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    memory = _visible_memory(db, memory_id, context)
    try:
        review_memory(
            db,
            memory,
            MemoryReview(
                decision=request.decision,
                reason=request.reason,
                reviewer_user_id=context.user.id,
                replacement_memory_id=request.replacement_memory_id,
            ),
        )
    except MemoryTransitionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    app_request.app.state.request_missing_memory_vector(db, memory)
    db.commit()
    return memory


# --- R4 M8a: the company glossary.  Administrators write and approve; every
# member may read what is in force.


class GlossaryCreate(BaseModel):
    term: str = Field(min_length=1, max_length=128)
    definition: str = Field(min_length=1, max_length=2000)
    kind: Literal["metric", "entity", "rule"]
    aliases: list[str] = Field(default_factory=list, max_length=20)
    metric_definition_ref: str | None = Field(default=None, max_length=128)


class GlossaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    term: str
    aliases: list[str]
    definition: str
    kind: str
    metric_definition_ref: str | None
    status: str
    version: int
    created_by: int | None
    created_at: datetime
    approved_by: int | None
    approved_at: datetime | None
    retired_by: int | None
    retired_at: datetime | None


def _glossary_term(
    db: Session, term_id: int, context: CurrentCompanyContext
) -> GlossaryTerm:
    row = db.get(GlossaryTerm, term_id)
    if row is None or row.company_id != context.company.id:
        raise HTTPException(status_code=404, detail="term not found")
    return row


@router.get("/glossary", response_model=list[GlossaryOut])
def list_glossary(
    status: Literal["draft", "approved", "retired"] | None = Query(default=None),
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    """Members see the terms in force; drafts and history are for administrators."""
    if not _is_admin(context):
        status = "approved"
    query = db.query(GlossaryTerm).filter(GlossaryTerm.company_id == context.company.id)
    if status is not None:
        query = query.filter(GlossaryTerm.status == status)
    return query.order_by(GlossaryTerm.term, GlossaryTerm.version).all()


@router.post("/glossary", response_model=GlossaryOut, status_code=201)
def create_glossary_draft(
    request: GlossaryCreate,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        draft = create_draft(
            db,
            company_id=context.company.id,
            user_id=context.user.id,
            term=request.term,
            definition=request.definition,
            kind=request.kind,
            aliases=request.aliases,
            metric_definition_ref=request.metric_definition_ref,
        )
    except GlossaryError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    db.commit()
    db.refresh(draft)
    return draft


@router.post("/glossary/{term_id}/approve", response_model=GlossaryOut)
def approve_glossary_term(
    term_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    row = _glossary_term(db, term_id, context)
    try:
        approve_term(db, row, approver_id=context.user.id)
    except GlossaryError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    db.commit()
    db.refresh(row)
    return row


@router.post("/glossary/{term_id}/retire", response_model=GlossaryOut)
def retire_glossary_term(
    term_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    row = _glossary_term(db, term_id, context)
    try:
        retire_term(db, row, user_id=context.user.id)
    except GlossaryError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    db.commit()
    db.refresh(row)
    return row
