from collections.abc import Generator
from contextlib import suppress

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import URL, event, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.settings import get_settings
from app.db.engine import create_value_free_engine

settings = get_settings()

database_url = URL.create(
    drivername="postgresql+psycopg",
    username=settings.database_user,
    password=settings.database_password.get_secret_value(),
    host=settings.database_host,
    port=settings.database_port,
    database=settings.database_name,
)

engine = create_value_free_engine(
    database_url,
    echo=settings.database_echo,
    pool_pre_ping=True,
    pool_size=settings.database_pool_size,
    max_overflow=settings.database_max_overflow,
    pool_timeout=settings.database_pool_timeout_seconds,
    # N-7: an unreachable database errors in seconds instead of hanging a worker.
    connect_args={"connect_timeout": 5},
)


@event.listens_for(engine, "handle_error")
def _drop_connection_cut_by_deadline(context) -> SoftTimeLimitExceeded | None:
    """W0-4: the task's time ran out inside a statement; drop this connection.

    psycopg leaves it mid-statement, where even ROLLBACK fails, and SQLAlchemy
    discards it by itself only for signals that are not an ``Exception``.
    """
    if not isinstance(context.original_exception, SoftTimeLimitExceeded):
        return None
    # Closing alone leaves the statement running, and its row locks held.
    with suppress(Exception):
        context.connection.connection.driver_connection.cancel_safe(timeout=5)
    context.is_disconnect = True
    context.invalidate_pool_on_disconnect = False
    # Early in a statement SQLAlchemy would wrap the signal in its own error.
    return SoftTimeLimitExceeded() if context.sqlalchemy_exception else None


SessionLocal = sessionmaker(
    autoflush=False,
    bind=engine,
    expire_on_commit=False,
)


def set_tenant_scope(db: Session, company_id: int) -> None:
    """Bind a Session to one company for the current and later transactions.

    PostgreSQL RLS is the final tenant boundary.  The value is deliberately
    held on the Session as well as set with ``SET LOCAL``: service code may
    commit between workflow stages, which starts a new database transaction.
    The ``after_begin`` hook below reapplies the scope without trusting a
    request, model, or Celery payload after it has been frozen server-side.
    """
    if (
        isinstance(company_id, bool)
        or not isinstance(company_id, int)
        or company_id <= 0
    ):
        raise ValueError("company_id must be a positive integer")

    db.info["tenant_company_id"] = company_id
    db.execute(
        text("SELECT set_config('app.company_id', :company_id, true)"),
        {"company_id": str(company_id)},
    )


@event.listens_for(Session, "after_begin")
def _apply_tenant_scope_on_transaction_start(
    session: Session, transaction, connection
) -> None:
    """Reapply the tenant GUC after commits when a scoped Session is reused."""
    company_id = session.info.get("tenant_company_id")
    if company_id is None:
        return
    connection.execute(
        text("SELECT set_config('app.company_id', :company_id, true)"),
        {"company_id": str(company_id)},
    )


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
