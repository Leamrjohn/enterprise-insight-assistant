"""A failed statement is reported without the values it carried.  All data is fake."""

import json
import logging
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

import psycopg
import pytest
from app.core.logging import JsonFormatter
from app.db.engine import create_value_free_engine
from app.db.session import engine as platform_engine
from app.modules.analysis.data import sql_executor
from app.modules.observability.metrics_exporter import read_only_engine
from psycopg.pq import DiagnosticField
from sqlalchemy import Enum, bindparam, event, text
from sqlalchemy.exc import SQLAlchemyError

VALUE = "Fakevalue"
BACKEND = Path(__file__).resolve().parents[3]


def _server_error(kind: type[psycopg.Error], primary: str, rest: str) -> psycopg.Error:
    """What psycopg raises: the whole report as text, its fields in ``diag``."""
    info = {DiagnosticField.MESSAGE_PRIMARY: primary.encode()}
    return kind(f"{primary}\n{rest}", info=info)


UNIQUE = (
    psycopg.errors.UniqueViolation,
    'duplicate key value violates unique constraint "uq_users_email"',
    f"DETAIL:  Key (email)=(first line\n{VALUE}) already exists.",
)
BAD_NUMBER = (
    psycopg.errors.InvalidTextRepresentation,
    f'invalid input syntax for type integer: "{VALUE}"',
    f"CONTEXT:  unnamed portal parameter $1 = '{VALUE}'",
)
BAD_SEARCH = (
    psycopg.errors.SyntaxError,
    f'syntax error in tsquery: "{VALUE}"',
    "",
)


def _logged() -> str:
    record = logging.LogRecord(
        "app.test", logging.ERROR, __file__, 1, "failed", None, sys.exc_info()
    )
    return JsonFormatter().format(record)


def _engine_failing_with(error: Exception):
    engine = create_value_free_engine("postgresql+psycopg://", creator=MagicMock)
    engine.dialect.initialize = lambda _connection: None

    @event.listens_for(engine, "do_execute")
    def fail(*_args):
        raise error

    return engine


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        (UNIQUE, "uq_users_email"),
        (BAD_NUMBER, "InvalidTextRepresentation"),
        (BAD_SEARCH, "SyntaxError"),
    ],
)
def test_platform_error_names_the_problem_but_not_the_value(error, kept):
    engine = _engine_failing_with(_server_error(*error))

    with engine.connect() as connection:
        try:
            connection.execute(text("INSERT INTO t VALUES (:v)"), {"v": VALUE})
        except SQLAlchemyError as exc:
            message, logged = f"{exc} {exc!r}", _logged()
        else:
            pytest.fail("the statement should have failed")

    assert VALUE not in message and VALUE not in logged
    assert kept in message and kept in logged
    assert "INSERT INTO t" in logged


def test_value_rejected_before_it_is_sent_is_left_out():
    engine = _engine_failing_with(AssertionError("must not reach the database"))
    choice = bindparam("v", type_=Enum("a", "b", validate_strings=True))
    statement = text("SELECT :v").bindparams(choice)

    with engine.connect() as connection:
        try:
            connection.execute(statement, {"v": VALUE})
        except SQLAlchemyError:
            logged = _logged()
        else:
            pytest.fail("the value should have been rejected")

    assert VALUE not in logged and "LookupError" in logged


def test_lost_connection_keeps_its_reason():
    """Nothing in it comes from a statement, and operators need it."""
    engine = _engine_failing_with(psycopg.OperationalError("server closed: timeout"))

    with (
        engine.connect() as connection,
        pytest.raises(SQLAlchemyError, match="server closed: timeout"),
    ):
        connection.execute(text("SELECT 1"))


@pytest.mark.parametrize("error", [UNIQUE, BAD_NUMBER, BAD_SEARCH])
@pytest.mark.parametrize("registered", [True, False])
def test_business_query_error_is_logged_without_values(
    monkeypatch, caplog, error, registered
):
    # Alembic's logging setup in an earlier test switches existing loggers off.
    monkeypatch.setattr(sql_executor.logger, "disabled", False)
    connection = MagicMock()
    connection.cursor.return_value.execute.side_effect = _server_error(*error)
    monkeypatch.setattr(
        sql_executor, "_connection_details", lambda _source: MagicMock()
    )
    monkeypatch.setattr(sql_executor, "_begin_readonly_session", MagicMock())
    monkeypatch.setattr(sql_executor.psycopg, "connect", lambda **_: connection)

    with pytest.raises(psycopg.Error) as failure:
        if registered:
            sql_executor.execute_registered_readonly_query(
                "SELECT %(v)s", {"v": VALUE}, data_source=None
            )
        else:
            sql_executor.execute_readonly_sql(
                "SELECT total_amount FROM sales_orders",
                {"sales_orders"},
                data_source=None,
            )

    assert VALUE not in str(failure.value)
    assert caplog.records
    for record in caplog.records:
        assert VALUE not in JsonFormatter().format(record)
        assert VALUE not in str(record.__dict__.get("error"))
    (failed,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    logged = JsonFormatter().format(failed)
    assert json.loads(logged)["sqlstate"] == error[0].sqlstate
    assert "SELECT" not in logged
    # SQL repair reads the reason from here.
    assert failure.value.diag.message_primary == error[1]


def test_every_engine_is_created_value_free():
    assert platform_engine.hide_parameters
    assert read_only_engine().hide_parameters
    direct = [
        str(path.relative_to(BACKEND))
        for folder in ("app", "migrations", "scripts")
        for path in (BACKEND / folder).rglob("*.py")
        if re.search(r"\b(create_engine|engine_from_config)\b", path.read_text("utf-8"))
    ]
    assert direct == [str(Path("app/db/engine.py"))]
