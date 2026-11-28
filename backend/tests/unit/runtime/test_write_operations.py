"""T13: a write is proposed once, decided by the right person, applied once."""

from dataclasses import replace
from datetime import timedelta

import pytest
from app.db.session import set_tenant_scope
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.runtime.tools import catalog
from app.modules.runtime.tools.definition import ToolDefinition
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes import service
from app.modules.runtime.writes.models import WriteOperation
from app.modules.workflow.models import AnalysisTask
from pydantic import BaseModel, ConfigDict


class _NoteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str


LOW = ToolDefinition(
    name="fake_low_write",
    contract_version="fake_low_write/v1",
    input_model=_NoteArgs,
    permission="report:read",
    data_class="business_internal",
    side_effect="write",
    risk="low",
    output_model=service.WriteReceipt,
    to_evidence=service.write_receipt_evidence,
)
MEDIUM = replace(
    LOW,
    name="fake_medium_write",
    contract_version="fake_medium_write/v1",
    risk="medium",
)
HIGH = replace(
    LOW, name="fake_high_write", contract_version="fake_high_write/v1", risk="high"
)


@pytest.fixture
def effects(monkeypatch):
    """Register the three fake write tools; every apply and undo is recorded."""
    log: list[tuple[str, int]] = []

    def apply(db, operation):
        log.append(("apply", operation.id))
        return {"saved": operation.arguments["note"]}

    def undo(db, operation):
        log.append(("undo", operation.id))

    monkeypatch.setattr(catalog, "TOOLS", (*catalog.TOOLS, LOW, MEDIUM, HIGH))
    for definition in (LOW, MEDIUM, HIGH):
        monkeypatch.setitem(
            service.HANDLERS, definition.name, service.WriteHandler(apply, undo)
        )
    default_registry.cache_clear()
    yield log
    default_registry.cache_clear()


@pytest.fixture
def world(db_session):
    initiator = User(name="write-initiator", api_key="write-initiator-key")
    admin = User(name="write-admin", api_key="write-admin-key")
    company = Company(name="write-company")
    db_session.add_all([initiator, admin, company])
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add_all(
        [
            CompanyMember(company_id=company.id, user_id=initiator.id, role="analyst"),
            CompanyMember(company_id=company.id, user_id=admin.id, role="admin"),
        ]
    )
    task = AnalysisTask(
        user_id=initiator.id,
        company_id=company.id,
        question="保存这份报告",
        status="running",
        stage="querying_data",
    )
    db_session.add(task)
    db_session.flush()
    return {"initiator": initiator, "admin": admin, "company": company, "task": task}


def _propose(db, world, definition, note="周报"):
    return service.propose(
        db,
        company_id=world["company"].id,
        task_id=world["task"].id,
        actor_id=world["initiator"].id,
        definition=definition,
        arguments={"note": note},
    )


def _decide(db, world, operation, who, *, approve=True, now=None):
    return service.decide(
        db,
        operation_id=operation.id,
        company_id=world["company"].id,
        actor_id=world[who].id,
        actor_role="admin" if who == "admin" else "analyst",
        approve=approve,
        now=now,
    )


def test_same_request_twice_is_one_operation_and_one_side_effect(
    db_session, world, effects
):
    first = _propose(db_session, world, LOW)
    second = _propose(db_session, world, LOW)

    assert first.id == second.id
    assert first.status == "applied"
    assert effects == [("apply", first.id)]
    assert db_session.query(WriteOperation).count() == 1


def test_different_arguments_are_different_operations(db_session, world, effects):
    assert (
        _propose(db_session, world, LOW, "甲").id
        != _propose(db_session, world, LOW, "乙").id
    )


def test_medium_waits_for_the_initiator_and_applies_once(db_session, world, effects):
    operation = _propose(db_session, world, MEDIUM)
    assert operation.status == "pending_approval"
    assert effects == []

    _decide(db_session, world, operation, "initiator")
    with pytest.raises(service.WriteConflict):
        _decide(db_session, world, operation, "initiator")

    assert operation.status == "applied"
    assert effects == [("apply", operation.id)]


def test_rejected_write_never_runs(db_session, world, effects):
    operation = _propose(db_session, world, MEDIUM)

    _decide(db_session, world, operation, "initiator", approve=False)
    with pytest.raises(service.WriteConflict):
        _decide(db_session, world, operation, "initiator")

    assert operation.status == "rejected"
    assert effects == []


def test_high_risk_needs_an_admin(db_session, world, effects):
    operation = _propose(db_session, world, HIGH)

    with pytest.raises(service.WriteForbidden):
        _decide(db_session, world, operation, "initiator")
    assert effects == []

    _decide(db_session, world, operation, "admin")
    assert operation.status == "applied"
    assert effects == [("apply", operation.id)]


def test_approval_rechecks_the_initiators_permission(db_session, world, effects):
    operation = _propose(db_session, world, HIGH)
    db_session.query(CompanyMember).filter_by(user_id=world["initiator"].id).update(
        {"role": "viewer"}
    )

    with pytest.raises(service.WriteForbidden):
        _decide(db_session, world, operation, "admin")
    assert effects == []


def test_undo_inside_the_window_and_not_after(db_session, world, effects):
    kept = _propose(db_session, world, LOW, "保留")
    late = _propose(db_session, world, LOW, "过期")

    service.undo(
        db_session,
        operation_id=kept.id,
        company_id=world["company"].id,
        actor_id=world["initiator"].id,
        actor_role="analyst",
    )
    with pytest.raises(service.WriteConflict):
        service.undo(
            db_session,
            operation_id=late.id,
            company_id=world["company"].id,
            actor_id=world["initiator"].id,
            actor_role="analyst",
            now=late.undo_until + timedelta(seconds=1),
        )

    assert kept.status == "undone"
    assert late.status == "applied"
    assert ("undo", kept.id) in effects and ("undo", late.id) not in effects


def test_failed_apply_rolls_back_its_partial_write(
    db_session, world, effects, monkeypatch
):
    def half_then_fail(db, operation):
        world["task"].question = "写了一半"
        db.flush()
        raise RuntimeError("disk full")

    monkeypatch.setitem(
        service.HANDLERS, LOW.name, service.WriteHandler(half_then_fail)
    )

    operation = _propose(db_session, world, LOW)
    db_session.refresh(world["task"])

    assert operation.status == "failed"
    assert operation.error_code == "write_apply_failed"
    assert world["task"].question == "保存这份报告"


def test_other_company_cannot_find_or_decide(db_session, world, effects):
    operation = _propose(db_session, world, MEDIUM)
    other = Company(name="write-other")
    db_session.add(other)
    db_session.flush()

    decided = service.decide(
        db_session,
        operation_id=operation.id,
        company_id=other.id,
        actor_id=world["initiator"].id,
        actor_role="owner",
        approve=True,
    )

    assert decided is None
    assert operation.status == "pending_approval"
    assert effects == []


@pytest.mark.parametrize(
    ("risk", "actor", "role", "allowed"),
    [
        ("medium", "initiator", "analyst", True),
        ("medium", "other", "admin", False),  # the initiator confirms, not an admin
        ("high", "other", "admin", True),
        ("high", "other", "owner", True),
        ("high", "initiator", "analyst", False),
        ("low", "initiator", "owner", False),  # never pending
    ],
)
def test_who_may_decide(risk, actor, role, allowed):
    operation = WriteOperation(actor_id=1, risk=risk)

    assert (
        service.may_decide(
            operation, actor_id=1 if actor == "initiator" else 2, actor_role=role
        )
        is allowed
    )
