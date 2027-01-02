"""#550: the readiness check releases its database connection before the slower
object storage and capacity checks."""

from typing import cast

from app.modules.observability import health_service
from sqlalchemy.orm import Session


class _Session:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def close(self) -> None:
        self.events.append("close")


def test_the_connection_is_released_before_the_slower_checks(monkeypatch):
    events: list[str] = []
    monkeypatch.setattr(health_service, "check_database", lambda db: True)
    monkeypatch.setattr(health_service, "check_redis", lambda: True)
    monkeypatch.setattr(
        health_service,
        "check_object_storage",
        lambda: events.append("object_storage") or "ok",
    )
    monkeypatch.setattr(
        health_service,
        "check_task_capacity",
        lambda: events.append("task_capacity") or "ok",
    )

    readiness = health_service.get_readiness_service(cast(Session, _Session(events)))

    assert readiness["status"] == "ok"
    assert events == ["close", "object_storage", "task_capacity"]
