"""#398: the evidence check places * columns itself, so PostgreSQL has to agree."""

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session
from tests.unit.analysis.test_query_result_validator import CTES, STAR_ORDERS


@pytest.mark.parametrize(("sql", "columns"), STAR_ORDERS)
def test_postgres_orders_star_columns_as_the_evidence_check_does(
    db_session: Session, sql: str, columns: str
) -> None:
    cursor = db_session.execute(text(CTES + sql)).cursor
    assert cursor is not None
    assert [column[0] for column in cursor.description] == columns.split()
