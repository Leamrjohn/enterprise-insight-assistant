"""引用校验器 —— 检查答案中的引用是否真实存在"""

from app.db.session import SessionLocal, set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.repository import visible_document_ids
from app.modules.reporting.citation_patterns import CITATION_PATTERN


def validate_citations(
    answer: str,
    user_id: int,
    *,
    company_id: int | None = None,
    allowed_chunk_ids: set[int] | None = None,
) -> tuple[bool, list[int]]:
    """
    校验答案中的引用编号是否真实存在，且在任务所属公司里对当前用户可见。

    返回：(is_valid, invalid_ids)
    """
    result = list(CITATION_PATTERN.finditer(answer))
    if not result:
        return (True, [])

    chunk_ids = [int(match.group(1) or match.group(2)) for match in result]
    unique_ids = list(dict.fromkeys(chunk_ids))
    if allowed_chunk_ids is not None:
        out_of_scope = [cid for cid in unique_ids if cid not in allowed_chunk_ids]
        if out_of_scope:
            return False, out_of_scope
    # Audit 4: the task's company, never one guessed from the user's memberships.
    if company_id is None:
        return (False, unique_ids)

    db = SessionLocal()
    try:
        set_tenant_scope(db, company_id)
        # One query for every chunk (audit 14), then the shared visibility rule.
        document_of = dict(
            db.query(DocumentChunk.id, DocumentChunk.document_id)
            .filter(DocumentChunk.id.in_(unique_ids))
            .all()
        )
        visible = visible_document_ids(
            db,
            company_id=company_id,
            user_id=user_id,
            document_ids=set(document_of.values()),
        )
        invalid = [cid for cid in unique_ids if document_of.get(cid) not in visible]
        return (not invalid, invalid)
    finally:
        db.close()
