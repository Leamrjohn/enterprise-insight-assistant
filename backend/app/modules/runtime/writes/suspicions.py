"""T14: the suspected-data labels later tasks must read as unconfirmed."""

from typing import Any

from app.modules.runtime.writes.models import WriteOperation
from app.modules.runtime.writes.platform_models import DataSuspicion
from sqlalchemy.orm import Session

# A label stands while the write that made it stands: rejected, failed and
# undone writes take their labels with them, and the ops script clears it.
_STANDING = ("pending_approval", "applied")
MAX_SUSPICIONS = 20


def open_suspicions(
    db: Session, *, company_id: int, data_source_id: int
) -> list[dict[str, Any]]:
    rows = (
        db.query(DataSuspicion)
        .join(WriteOperation, WriteOperation.id == DataSuspicion.write_operation_id)
        .filter(
            DataSuspicion.company_id == company_id,
            DataSuspicion.data_source_id == data_source_id,
            DataSuspicion.cleared_at.is_(None),
            WriteOperation.status.in_(_STANDING),
        )
        .order_by(DataSuspicion.id.desc())
        .limit(MAX_SUSPICIONS)
        .all()
    )
    return [
        {
            "table": row.table_name,
            "key_column": row.key_column,
            "key_value": row.key_value,
            "column": row.column_name,
            "note": row.note,
        }
        for row in rows
    ]
