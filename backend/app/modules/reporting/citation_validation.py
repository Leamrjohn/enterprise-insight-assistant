"""引用校验器 —— 检查答案中的引用是否真实存在"""

from collections.abc import Iterable

from app.db.session import SessionLocal, set_tenant_scope
from app.modules.documents.chunk_repository import standing_citations
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.repository import visible_document_ids
from app.modules.reporting.citation_patterns import citation_ids


def validate_citations(
    answer: str,
    user_id: int,
    *,
    company_id: int | None = None,
    allowed_chunk_ids: set[int] | None = None,
    evidences: Iterable[dict] = (),
) -> tuple[bool, list[int]]:
    """
    校验答案中的引用编号是否真实存在，且在任务所属公司里对当前用户可见。

    evidences 是本次检索到的证据：记了来源的，一律凭其中的哈希核对文字并找到
    所属文档，编号还在也不例外（资料改了、还没重新入库时旧编号仍在）；
    可见性规则照常适用。

    返回：(is_valid, invalid_ids)
    """
    unique_ids = citation_ids(answer)
    if not unique_ids:
        return (True, [])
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
        by_text = [
            evidence
            for evidence in evidences
            if evidence.get("chunk_id") in unique_ids and evidence.get("source")
        ]
        for evidence in by_text:
            document_of.pop(evidence["chunk_id"], None)
        document_of.update(
            standing_citations(db, company_id=company_id, citations=by_text)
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
