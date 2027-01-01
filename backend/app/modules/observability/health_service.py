from app.modules.observability.repository import (
    check_database,
    check_object_storage,
    check_redis,
    check_task_capacity,
)
from sqlalchemy.orm import Session


def get_readiness_service(
    db: Session, *, prompt_set_version: str | None = None
) -> dict[str, str | None]:
    database_ok = check_database(db)
    # #550: give the connection back before the slower checks below, so a burst of
    # readiness probes does not hold the pool for seconds.
    db.close()
    if not database_ok:
        return {
            "status": "unavailable",
            "database": "unavailable",
            "redis": "unknown",
            "object_storage": "unknown",
            "task_capacity": "unknown",
            "prompt_set_version": prompt_set_version,
        }
    if not check_redis():
        return {
            "status": "unavailable",
            "database": "ok",
            "redis": "unavailable",
            "object_storage": "unknown",
            "task_capacity": "unknown",
            "prompt_set_version": prompt_set_version,
        }
    object_storage = check_object_storage()
    if object_storage == "unavailable":
        return {
            "status": "unavailable",
            "database": "ok",
            "redis": "ok",
            "object_storage": "unavailable",
            "task_capacity": "unknown",
            "prompt_set_version": prompt_set_version,
        }

    task_capacity = check_task_capacity()
    if task_capacity == "unavailable":
        return {
            "status": "unavailable",
            "database": "ok",
            "redis": "ok",
            "object_storage": object_storage,
            "task_capacity": "unavailable",
            "prompt_set_version": prompt_set_version,
        }

    return {
        "status": "ok",
        "database": "ok",
        "redis": "ok",
        "object_storage": object_storage,
        "task_capacity": task_capacity,
        "prompt_set_version": prompt_set_version,
    }
