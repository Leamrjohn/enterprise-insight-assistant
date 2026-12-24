"""Database engines whose errors and logs name the problem, never the data."""

import psycopg
from sqlalchemy import URL, Engine, create_engine, event
from sqlalchemy.engine import ExceptionContext


def drop_values(exc: BaseException) -> None:
    """Rewrite a statement's error text in place, without the values it quotes.

    PostgreSQL repeats row values in DETAIL and CONTEXT.  Data errors, and syntax
    errors in a text-search query, also quote the value in the main message.
    ``diag`` keeps the full report for code that reads it.  A UnicodeError builds its
    text from its own fields, so it still shows the one character it stopped at.
    """
    if isinstance(
        exc, (psycopg.DataError, psycopg.errors.SyntaxError, ValueError, LookupError)
    ):
        exc.args = ("message left out, it may quote data",)
    elif isinstance(exc, psycopg.Error) and exc.diag.message_primary:
        exc.args = (exc.diag.message_primary,)
    # Only the declared cause: the implicit context may be an unrelated failure.
    if exc.__cause__ is not None:
        drop_values(exc.__cause__)


def _drop_values_from_wrapped_error(context: ExceptionContext) -> None:
    original = context.original_exception
    drop_values(original)
    if context.sqlalchemy_exception is not None:
        # SQLAlchemy copied the driver's text into its own error already.
        kind = type(original)
        context.sqlalchemy_exception.args = (
            f"({kind.__module__}.{kind.__name__}) {original}",
        )


def create_value_free_engine(url: str | URL, **options) -> Engine:
    """``create_engine`` for every engine here; use it instead of SQLAlchemy's own."""
    engine = create_engine(url, hide_parameters=True, **options)
    event.listen(engine, "handle_error", _drop_values_from_wrapped_error)
    return engine
