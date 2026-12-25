"""What PostgreSQL itself reports about a failed statement carries no values."""

import traceback

import pytest
from app.db.session import engine
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

VALUE = "Fakevalue"


@pytest.mark.parametrize(
    ("statement", "kept"),
    [
        ("INSERT INTO names VALUES (:v, 1), (:v, 2)", "names_key"),
        ("INSERT INTO names VALUES (:v, NULL)", "not-null"),
        ("SELECT CAST(:v AS integer)", "InvalidTextRepresentation"),
        ("SELECT CAST(:v AS jsonb)", "InvalidTextRepresentation"),
        ("SELECT to_tsquery('simple', :v || ' ' || :v)", "SyntaxError"),
    ],
)
def test_real_error_names_the_problem_but_not_the_value(
    migrated_test_database, statement, kept
):
    with engine.connect() as connection:
        connection.execute(
            text(
                "CREATE TEMP TABLE names (name text CONSTRAINT names_key UNIQUE,"
                " age integer NOT NULL) ON COMMIT DROP"
            )
        )
        with pytest.raises(DBAPIError) as failure:
            connection.execute(text(statement), {"v": VALUE})

    report = "".join(traceback.format_exception(failure.value))
    assert VALUE not in report
    assert kept in report
