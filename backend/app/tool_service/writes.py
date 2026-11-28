"""T11c: the platform's low-risk write tools, report_save and feedback_submit.

They live here, outside the module layers, because they read AnalysisTask
(workflow) while the write framework sits in runtime.  The processes that
apply writes (the API and the worker) call register_platform_writes() once.
Both tools only touch the caller's own company and only reports the
initiator may read now (report_readable_by, the T11b rule).
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.modules.runtime.writes import service
from app.modules.runtime.writes.models import WriteOperation
from app.modules.runtime.writes.platform_models import ReportFeedback, SavedReport
from app.modules.workflow.models import AnalysisTask
from app.tool_service.history import report_readable_by


def _readable_task(db: Session, operation: WriteOperation) -> AnalysisTask:
    """The task the arguments name, if the initiator may read its report now."""
    task = db.get(AnalysisTask, operation.arguments["task_id"])
    if task is None or not report_readable_by(
        db, company_id=operation.company_id, actor_id=operation.actor_id, task=task
    ):
        raise service.WriteRejected("report_not_readable")
    return task


def save_report(db: Session, operation: WriteOperation) -> dict[str, Any]:
    """Save the named report for the initiator under the given title.

    1. task = _readable_task(db, operation)  (raises when it may not be read);
    2. if the initiator already has a live save of this task (SavedReport with
       the same user_id and task_id, deleted_at None), change nothing and
       return {"saved_report_id": its id, "already_saved": True};
    3. otherwise add a SavedReport(company_id, user_id=operation.actor_id,
       task_id, title, write_operation_id=operation.id), flush, and return
       {"saved_report_id": the new id, "already_saved": False}.
    """
    task = _readable_task(db, operation)
    existing = (
        db.query(SavedReport)
        .filter_by(user_id=operation.actor_id, task_id=task.id, deleted_at=None)
        .first()
    )
    if existing is not None:
        return {"saved_report_id": existing.id, "already_saved": True}
    row = SavedReport(
        company_id=operation.company_id,
        user_id=operation.actor_id,
        task_id=task.id,
        title=operation.arguments["title"],
        write_operation_id=operation.id,
    )
    db.add(row)
    db.flush()
    return {"saved_report_id": row.id, "already_saved": False}


def submit_feedback(db: Session, operation: WriteOperation) -> dict[str, Any]:
    task = _readable_task(db, operation)
    row = ReportFeedback(
        company_id=operation.company_id,
        user_id=operation.actor_id,
        task_id=task.id,
        kind=operation.arguments["kind"],
        comment=operation.arguments.get("comment", ""),
        write_operation_id=operation.id,
    )
    db.add(row)
    db.flush()
    return {"feedback_id": row.id}


def _soft_delete(model: type[SavedReport] | type[ReportFeedback]):
    def undo(db: Session, operation: WriteOperation) -> None:
        # Only the row this write made; an "already saved" write made none.
        db.query(model).filter(
            model.write_operation_id == operation.id, model.deleted_at.is_(None)
        ).update({"deleted_at": datetime.now(UTC)})

    return undo


PLATFORM_HANDLERS = {
    "report_save": service.WriteHandler(save_report, _soft_delete(SavedReport)),
    "feedback_submit": service.WriteHandler(
        submit_feedback, _soft_delete(ReportFeedback)
    ),
}


def register_platform_writes() -> None:
    service.HANDLERS.update(PLATFORM_HANDLERS)
