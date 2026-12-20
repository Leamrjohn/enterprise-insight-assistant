import pytest

"""T13: the approval API over HTTP, scoped to the caller's company."""

from app.db.session import set_tenant_scope
from app.modules.organizations.models import Company
from app.modules.runtime.writes.models import WriteOperation
from tests.unit.runtime.test_write_operations import HIGH, effects  # noqa: F401

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")


def _pending(db_session, company_id, actor_id, note="下线旧制度"):
    set_tenant_scope(db_session, company_id)  # RLS: rows land only in that company
    operation = WriteOperation(
        company_id=company_id,
        actor_id=actor_id,
        tool_name=HIGH.name,
        risk="high",
        idempotency_key=f"key-{note}",
        arguments={"note": note},
        status="pending_approval",
    )
    db_session.add(operation)
    db_session.commit()
    return operation


def test_owner_lists_approves_and_undoes(client, db_session, test_user, effects):  # noqa: F811
    company = client.post("/companies", json={"name": "写操作公司"}).json()
    operation = _pending(db_session, company["id"], test_user.id)

    listed = client.get("/write-operations")
    approved = client.post(f"/write-operations/{operation.id}/approve", json={})
    again = client.post(f"/write-operations/{operation.id}/approve", json={})
    undone = client.post(f"/write-operations/{operation.id}/undo")
    looked_up = client.get(f"/write-operations/{operation.id}")

    assert [item["id"] for item in listed.json()] == [operation.id]
    assert approved.status_code == 200
    assert approved.json()["status"] == "applied"
    assert again.status_code == 409
    assert undone.json()["status"] == "undone"
    assert looked_up.json()["status"] == "undone"
    assert effects == [("apply", operation.id), ("undo", operation.id)]


def test_another_companys_operation_is_not_found(
    client,
    db_session,
    test_user,
    effects,  # noqa: F811
):
    client.post("/companies", json={"name": "我的公司"})
    other = Company(name="别人的公司")
    db_session.add(other)
    db_session.flush()
    operation = _pending(db_session, other.id, test_user.id)

    approved = client.post(f"/write-operations/{operation.id}/approve", json={})
    looked_up = client.get(f"/write-operations/{operation.id}")

    assert approved.status_code == 404
    assert looked_up.status_code == 404
    assert effects == []
