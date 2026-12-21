"""N-13: owners/admins choose which discovered columns analysis may read."""

import pytest
from app.db.session import set_tenant_scope
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.organizations import api as organizations_api
from app.modules.organizations.models import (
    BusinessDataSource,
    Company,
    CompanyMember,
    PlatformDataConnection,
    SchemaSnapshot,
)
from fastapi.testclient import TestClient


@pytest.fixture
def setup(db_session, test_user):
    company = Company(name="n13-company")
    db_session.add(company)
    db_session.flush()
    member = CompanyMember(
        company_id=company.id, user_id=test_user.id, role="admin", status="approved"
    )
    db_session.add(member)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    connection = PlatformDataConnection(
        company_id=company.id,
        name="n13-conn",
        host="db",
        port=5432,
        database="business",
        username="reader",
        schema_name="public",
        credential_ref="env:UNUSED",
        status="active",
        created_by_operator="test",
    )
    db_session.add(connection)
    db_session.flush()
    source = BusinessDataSource(
        company_id=company.id,
        name="n13-source",
        connection_config={},
        credential_env_var="UNUSED",
        connection=connection,
    )
    db_session.add(source)
    db_session.flush()
    snapshot = SchemaSnapshot(
        company_id=company.id,
        data_source_id=source.id,
        fingerprint="f" * 64,
        # A pre-N-13 snapshot: no flags, so everything is open.
        catalog={
            "tables": {
                "customers": [{"name": "name"}, {"name": "phone"}],
                "users": [{"name": "name"}, {"name": "password_hash"}],
            }
        },
        discovered_by_user_id=test_user.id,
    )
    db_session.add(snapshot)
    db_session.flush()
    url = f"/company/data-sources/{source.id}/schema-snapshots/{snapshot.id}/exposure"
    return member, snapshot, url


def test_admin_closes_columns_and_the_choice_is_logged(
    client: TestClient, db_session, setup, monkeypatch
) -> None:
    _, snapshot, url = setup
    logged: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        organizations_api.logger, "info", lambda msg, extra: logged.append((msg, extra))
    )
    response = client.put(url, json={"open_columns": {"customers": ["name"]}})

    assert response.status_code == 200, response.text
    db_session.refresh(snapshot)
    catalog = SnapshotCatalog.from_snapshot(snapshot.catalog)
    assert catalog.columns_for("customers") == {"name"}
    assert not catalog.has_table("users")  # left out of the request = closed
    [(message, extra)] = logged
    assert message == "schema exposure changed"
    assert extra["closed"] == ["customers.phone", "users.name", "users.password_hash"]
    assert extra["opened"] == []


@pytest.mark.parametrize(
    "open_columns",
    [
        {"orders": ["id"]},  # table not in the snapshot
        {"customers": ["email"]},  # column not in the snapshot
        {"users": ["password_hash"]},  # credentials can never be opened
    ],
)
def test_requests_that_do_not_fit_the_snapshot_are_refused(
    client: TestClient, db_session, setup, open_columns
) -> None:
    _, snapshot, url = setup
    before = dict(snapshot.catalog)

    response = client.put(url, json={"open_columns": open_columns})

    assert response.status_code == 422
    db_session.refresh(snapshot)
    assert snapshot.catalog == before


def test_an_analyst_cannot_change_what_is_open(
    client: TestClient, db_session, setup
) -> None:
    member, _, url = setup
    member.role = "analyst"
    db_session.flush()

    response = client.put(url, json={"open_columns": {"customers": ["name"]}})

    assert response.status_code == 403
