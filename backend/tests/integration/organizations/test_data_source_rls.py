"""P0-c: the database keeps each company to its own data connections, sources and snapshots."""

import pytest
from app.db.session import set_tenant_scope
from app.modules.identity.models import User
from app.modules.organizations.models import (
    BusinessDataSource,
    Company,
    PlatformDataConnection,
    SchemaSnapshot,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

_MODELS = (PlatformDataConnection, BusinessDataSource, SchemaSnapshot)


def _company_with_source(db, name: str) -> Company:
    company = Company(name=name)
    user = User(name=f"{name}-user", api_key=f"{name}-key")
    db.add_all([company, user])
    db.flush()
    set_tenant_scope(db, company.id)
    connection = PlatformDataConnection(
        company_id=company.id,
        name=f"{name}-conn",
        host="db",
        port=5432,
        database="business",
        username="reader",
        schema_name="public",
        credential_ref="env:UNUSED",
        status="active",
        created_by_operator="test",
    )
    db.add(connection)
    db.flush()
    source = BusinessDataSource(
        company_id=company.id,
        name=f"{name}-source",
        connection_config={},
        credential_env_var="UNUSED",
        connection=connection,
    )
    db.add(source)
    db.flush()
    db.add(
        SchemaSnapshot(
            company_id=company.id,
            data_source_id=source.id,
            fingerprint="f" * 64,
            catalog={"tables": {}},
            discovered_by_user_id=user.id,
        )
    )
    db.flush()
    return company


def _clear_scope(db) -> None:
    db.info.pop("tenant_company_id", None)
    db.execute(text("RESET app.company_id"))


def test_a_query_without_company_condition_sees_only_the_scoped_company(
    db_session,
) -> None:
    first = _company_with_source(db_session, "rls-src-first")
    second = _company_with_source(db_session, "rls-src-second")

    set_tenant_scope(db_session, second.id)
    for model in _MODELS:
        # No company predicate on purpose: RLS is the backstop.
        companies = {row.company_id for row in db_session.query(model).all()}
        assert companies == {second.id}, model.__tablename__
    assert first.id != second.id


def test_no_scope_sees_zero_rows(db_session) -> None:
    _company_with_source(db_session, "rls-src-unscoped")

    _clear_scope(db_session)
    for model in _MODELS:
        assert db_session.query(model).count() == 0, model.__tablename__


def test_registering_a_connection_for_another_company_is_refused(
    db_session,
) -> None:
    first = _company_with_source(db_session, "rls-src-writer")
    second = _company_with_source(db_session, "rls-src-target")

    set_tenant_scope(db_session, first.id)
    db_session.add(
        PlatformDataConnection(
            company_id=second.id,
            name="smuggled",
            host="db",
            port=5432,
            database="business",
            username="reader",
            schema_name="public",
            credential_ref="env:UNUSED",
            status="active",
            created_by_operator="test",
        )
    )
    with pytest.raises(DBAPIError, match="row-level security"):
        db_session.flush()


def test_a_snapshot_cannot_point_at_another_companys_source(db_session) -> None:
    first = _company_with_source(db_session, "rls-snap-writer")
    second = _company_with_source(db_session, "rls-snap-target")
    set_tenant_scope(db_session, second.id)
    target_source_id = db_session.query(BusinessDataSource).one().id
    user_id = db_session.query(SchemaSnapshot).one().discovered_by_user_id

    set_tenant_scope(db_session, first.id)
    db_session.add(
        SchemaSnapshot(
            company_id=first.id,
            data_source_id=target_source_id,
            fingerprint="f" * 64,
            catalog={"tables": {}},
            discovered_by_user_id=user_id,
        )
    )
    with pytest.raises(DBAPIError):
        db_session.flush()
