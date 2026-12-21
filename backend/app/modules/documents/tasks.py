import logging
from datetime import timedelta

from app.core.celery_app import celery_app
from app.core.settings import get_settings
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.documents.ingestion import process_document_chunks
from app.modules.documents.models import Documents
from app.modules.organizations.models import Company
from sqlalchemy import func, select, update

logger = logging.getLogger(__name__)

# W0-12: longer than any real indexing run; a document pending or processing
# for this long lost its queue message or its worker.
STRANDED_AFTER = timedelta(minutes=15)


@celery_app.task
def process_document_task(document_id: int, company_id: int) -> None:
    """异步切分文档并生成、保存 Embedding。"""
    db = SessionLocal()
    try:
        set_tenant_scope(db, company_id)
        document = db.get(Documents, document_id)
        if document is None or document.company_id != company_id:
            logger.error("Document %s not found", document_id)
            return

        claimed_version = db.execute(
            update(Documents)
            .where(
                Documents.id == document_id,
                Documents.status == "pending",
            )
            .values(
                status="processing",
                error_message=None,
            )
            .returning(Documents.updated_at)
        ).scalar_one_or_none()

        if claimed_version is None:
            logger.info(
                "Document %s is no longer pending; skipping duplicate task",
                document_id,
            )
            return

        db.commit()
        db.refresh(document)
        process_document_chunks(
            db=db,
            document=document,
            settings=get_settings(),
            # W0-12 (antigravity #2009): the version this claim took; an edit
            # between the claim and the run is not overwritten back.
            claimed_version=claimed_version,
        )

    except Exception:
        logger.exception(
            "Document ingestion task failed", extra={"document_id": document_id}
        )
        raise
    finally:
        db.close()


@celery_app.task(name="app.modules.documents.tasks.recover_stranded_documents")
def recover_stranded_documents() -> int:
    """W0-12: queue again every document a crash or a lost message stranded.

    A stranded ``processing`` row goes back to ``pending`` so the next run can
    claim it; the version check in ingestion keeps a late original run from
    overwriting it.
    """
    db = SessionLocal()
    stranded: list[tuple[int, int]] = []
    try:
        company_ids = db.scalars(select(Company.id).order_by(Company.id)).all()
        for company_id in company_ids:
            set_tenant_scope(db, company_id)
            cutoff = func.now() - STRANDED_AFTER
            ids = db.scalars(
                update(Documents)
                .where(
                    Documents.company_id == company_id,
                    Documents.status.in_(("pending", "processing")),
                    Documents.updated_at < cutoff,
                    Documents.retired_at.is_(None),
                )
                .values(status="pending", updated_at=func.now())
                .returning(Documents.id)
            ).all()
            db.commit()
            stranded.extend((document_id, company_id) for document_id in ids)
    finally:
        db.close()
    for document_id, company_id in stranded:
        try:
            process_document_task.delay(document_id=document_id, company_id=company_id)
        except Exception:
            logger.exception("Document %s could not be queued again", document_id)
    return len(stranded)
