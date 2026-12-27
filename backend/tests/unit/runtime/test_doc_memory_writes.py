"""T11d: document and memory writes through the T13 framework."""

from datetime import date

import pytest
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.memory.models import AnalysisMemory
from app.modules.organizations.models import Company, CompanyMember
from app.modules.runtime.tools.authorization import documents_still_visible
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes import service
from app.modules.workflow.delivery.outbox import MEMORY_EMBEDDING_REQUESTED
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from app.modules.workflow.models import AnalysisTask
from app.tool_service import writes
from tests.unit.memory.test_memory_lifecycle import _report


@pytest.fixture
def world(db_session, tmp_path, monkeypatch):
    writes.register_platform_writes()
    settings = get_settings().model_copy(update={"storage_dir": tmp_path})
    monkeypatch.setattr(writes, "get_settings", lambda: settings)
    indexed: list[int] = []
    monkeypatch.setattr(
        writes, "_enqueue_indexing", lambda doc, _company: indexed.append(doc)
    )
    analyst = User(name="t11d-analyst", api_key="t11d-analyst-key")
    admin = User(name="t11d-admin", api_key="t11d-admin-key")
    company = Company(name="t11d-company")
    db_session.add_all([analyst, admin, company])
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add_all(
        [
            CompanyMember(company_id=company.id, user_id=analyst.id, role="analyst"),
            CompanyMember(company_id=company.id, user_id=admin.id, role="admin"),
        ]
    )
    current = AnalysisTask(
        user_id=analyst.id,
        company_id=company.id,
        question="帮我处理文档和记忆",
        status="running",
        stage="planning",
    )
    own = Documents(
        uploaded_by_user_id=analyst.id,
        company_id=company.id,
        name="旧制度.txt",
        source="test",
        content="旧内容",
        status="completed",
        min_view_role="any",
    )
    others = Documents(
        uploaded_by_user_id=admin.id,
        company_id=company.id,
        name="管理员的文档.txt",
        source="test",
        content="管理员内容",
        status="completed",
        min_view_role="any",
    )
    db_session.add_all([current, own, others])
    db_session.flush()
    folder = tmp_path / "import" / str(company.id)
    folder.mkdir(parents=True)
    (folder / "新制度.txt").write_text("新制度正文", encoding="utf-8")
    return {
        "db": db_session,
        "analyst": analyst,
        "admin": admin,
        "company": company,
        "current": current,
        "own": own,
        "others": others,
        "indexed": indexed,
    }


def _write(world, tool, **arguments):
    return service.propose(
        world["db"],
        company_id=world["company"].id,
        task_id=world["current"].id,
        actor_id=world["analyst"].id,
        definition=default_registry().get(tool),
        arguments=arguments,
    )


def _approve(world, operation):
    """Medium risk: the analyst confirms; high risk: the admin approves."""
    who = "admin" if operation.risk == "high" else "analyst"
    return service.decide(
        world["db"],
        operation_id=operation.id,
        company_id=world["company"].id,
        actor_id=world[who].id,
        actor_role=who,
        approve=True,
    )


def _undo(world, operation):
    return service.undo(
        world["db"],
        operation_id=operation.id,
        company_id=world["company"].id,
        actor_id=world["analyst"].id,
        actor_role="analyst",
    )


def test_risk_levels_follow_the_design():
    risks = {
        name: default_registry().get(name).risk
        for name in (
            "doc_ingest",
            "doc_update",
            "doc_retire",
            "doc_reindex",
            "memory_write",
            "memory_forget",
            "core_memory_edit",
        )
    }
    assert risks == {
        "doc_ingest": "medium",
        "doc_update": "medium",
        "doc_retire": "high",
        "doc_reindex": "high",
        "memory_write": "medium",
        "memory_forget": "high",
        "core_memory_edit": "medium",
    }


def test_ingest_waits_for_confirmation_then_indexes_after_commit(world):
    operation = _write(world, "doc_ingest", file_name="新制度.txt", min_view_role="any")
    assert operation.status == "pending_approval"
    assert world["indexed"] == []

    _approve(world, operation)
    document = world["db"].get(Documents, operation.result["document_id"])
    world["db"].commit()

    assert (document.status, document.source) == ("pending", "import")
    assert world["indexed"] == [document.id]


@pytest.mark.parametrize(
    ("file_name", "visibility", "code"),
    [
        ("..", "any", "import_file_missing"),
        ("不存在.txt", "any", "import_file_missing"),
        ("新制度.txt", "admin", "document_visibility_not_allowed"),  # analyst
    ],
)
def test_ingest_refusals_write_nothing(world, file_name, visibility, code):
    before = world["db"].query(Documents).count()
    operation = _approve(
        world,
        _write(world, "doc_ingest", file_name=file_name, min_view_role=visibility),
    )

    assert (operation.status, operation.error_code) == ("failed", code)
    assert world["db"].query(Documents).count() == before


def test_the_same_file_twice_is_a_duplicate(world):
    _approve(world, _write(world, "doc_ingest", file_name="新制度.txt"))
    again = _write(world, "doc_ingest", file_name="新制度.txt", min_view_role="admin")
    world["db"].query(CompanyMember).filter_by(user_id=world["analyst"].id).update(
        {"role": "admin"}
    )

    assert _approve(world, again).error_code == "document_duplicate"


def test_metadata_update_and_its_undo(world):
    operation = _approve(
        world, _write(world, "doc_update", document_id=world["own"].id, name="新名字")
    )
    assert world["own"].name == "新名字"

    _undo(world, operation)
    assert world["own"].name == "旧制度.txt"


def test_an_analyst_cannot_update_someone_elses_document(world):
    operation = _approve(
        world, _write(world, "doc_update", document_id=world["others"].id, name="x")
    )
    assert operation.error_code == "document_not_writable"


def test_new_content_becomes_the_next_version_and_undo_restores_the_old(world):
    own = world["own"]
    operation = _approve(
        world, _write(world, "doc_update", document_id=own.id, file_name="新制度.txt")
    )
    new = world["db"].get(Documents, operation.result["document_id"])

    assert (own.version_number, new.version_number) == (1, 2)
    assert own.superseded_by_document_id == new.id
    assert own.effective_to is not None

    _undo(world, operation)
    assert new.retired_at is not None
    assert (own.version_group, own.superseded_by_document_id, own.effective_to) == (
        None,
        None,
        None,
    )


def test_retire_needs_an_admin_hides_the_document_and_undo_brings_it_back(world):
    db, own = world["db"], world["own"]
    operation = _write(world, "doc_retire", document_id=own.id, reason="已废止")
    with pytest.raises(service.WriteForbidden):
        service.decide(
            db,
            operation_id=operation.id,
            company_id=world["company"].id,
            actor_id=world["analyst"].id,
            actor_role="analyst",
            approve=True,
        )
    assert own.retired_at is None

    _approve(world, operation)
    visible = documents_still_visible(
        db,
        company_id=world["company"].id,
        user_id=world["analyst"].id,
        document_ids=[own.id],
    )
    assert own.retired_at is not None and visible is False

    _undo(world, operation)
    assert own.retired_at is None


def test_reindex_marks_pending_and_refuses_a_busy_document(world):
    operation = _approve(
        world, _write(world, "doc_reindex", document_id=world["own"].id)
    )
    world["db"].commit()

    assert world["own"].status == "pending"
    assert world["indexed"] == [world["own"].id]
    assert operation.undo_until is None  # nothing a person reads changed

    busy = Documents(
        uploaded_by_user_id=world["analyst"].id,
        company_id=world["company"].id,
        name="处理中.txt",
        source="test",
        content="x",
        status="processing",
    )
    world["db"].add(busy)
    world["db"].flush()
    refused = _approve(world, _write(world, "doc_reindex", document_id=busy.id))
    assert refused.error_code == "document_busy"


def _finished(world, user) -> AnalysisTask:
    task = AnalysisTask(
        user_id=user.id,
        company_id=world["company"].id,
        question="华东回款",
        status="completed",
        stage="completed",
        result_data={"report": _report("华东回款正常").model_dump(mode="json")},
    )
    world["db"].add(task)
    world["db"].flush()
    return task


def _vector_requests(world) -> list[int]:
    return [
        task_id
        for (task_id,) in world["db"]
        .query(AnalysisTaskOutboxEvent.task_id)
        .filter_by(event_type=MEMORY_EMBEDDING_REQUESTED)
    ]


def test_memory_write_goes_through_the_gate_and_undo_revokes(world):
    task = _finished(world, world["analyst"])
    operation = _approve(
        world, _write(world, "memory_write", source_task_id=task.id, reason="记住")
    )
    memory = world["db"].get(AnalysisMemory, operation.result["memory_id"])

    assert (memory.source_task_id, memory.status) == (task.id, "active")
    assert _vector_requests(world) == [task.id]

    _undo(world, operation)
    assert memory.status == "revoked"


def test_memory_write_that_repeats_a_memory_requests_no_vector(world):
    first = _finished(world, world["analyst"])
    again = _finished(world, world["analyst"])
    for task in (first, again):
        operation = _approve(
            world, _write(world, "memory_write", source_task_id=task.id, reason="记住")
        )
    assert operation.result["created"] is False
    assert _vector_requests(world) == [first.id]


def test_memory_write_refuses_someone_elses_report(world):
    task = _finished(world, world["admin"])
    operation = _approve(
        world, _write(world, "memory_write", source_task_id=task.id, reason="记住")
    )
    assert operation.error_code == "report_not_own"


def test_memory_forget_needs_an_admin_and_undo_restores(world):
    task = _finished(world, world["analyst"])
    written = _approve(
        world, _write(world, "memory_write", source_task_id=task.id, reason="r")
    )
    memory = world["db"].get(AnalysisMemory, written.result["memory_id"])

    forgotten = _approve(
        world, _write(world, "memory_forget", memory_id=memory.id, reason="不对")
    )
    assert memory.status == "revoked"

    _undo(world, forgotten)
    assert memory.status == "active"


# --- N-1: an undo never overwrites a change made after the write -------------


def test_undo_refuses_when_the_document_changed_after_the_update(world):
    operation = _approve(
        world, _write(world, "doc_update", document_id=world["own"].id, name="新名字")
    )
    world["own"].name = "后来又改的名字"  # someone edited it after the write
    world["db"].flush()

    with pytest.raises(service.WriteConflict):
        _undo(world, operation)
    assert world["own"].name == "后来又改的名字"


def test_undo_refuses_when_a_newer_version_followed(world):
    own = world["own"]
    first = _approve(
        world, _write(world, "doc_update", document_id=own.id, file_name="新制度.txt")
    )
    second_doc = world["db"].get(Documents, first.result["document_id"])
    newer = Documents(
        uploaded_by_user_id=world["analyst"].id,
        company_id=world["company"].id,
        name="第三版.txt",
        source="test",
        content="第三版",
        status="completed",
        min_view_role="any",
        version_group=second_doc.version_group,
        version_number=(second_doc.version_number or 0) + 1,
    )
    world["db"].add(newer)
    world["db"].flush()

    with pytest.raises(service.WriteConflict):
        _undo(world, first)
    assert second_doc.retired_at is None


def test_undo_of_a_memory_write_refuses_when_the_memory_moved_on(world):
    task = _finished(world, world["analyst"])
    operation = _approve(
        world, _write(world, "memory_write", source_task_id=task.id, reason="记住")
    )
    memory = world["db"].get(AnalysisMemory, operation.result["memory_id"])
    memory.status = "flagged"  # a later review flagged it
    world["db"].flush()

    with pytest.raises(service.WriteConflict):
        _undo(world, operation)
    assert memory.status == "flagged"


def test_undo_of_a_forget_refuses_when_the_memory_is_no_longer_forgotten(world):
    task = _finished(world, world["analyst"])
    written = _approve(
        world, _write(world, "memory_write", source_task_id=task.id, reason="r")
    )
    memory = world["db"].get(AnalysisMemory, written.result["memory_id"])
    forgotten = _approve(
        world, _write(world, "memory_forget", memory_id=memory.id, reason="不对")
    )
    memory.status = "active"  # restored another way meanwhile
    memory.revoked = False
    world["db"].flush()

    with pytest.raises(service.WriteConflict):
        _undo(world, forgotten)


def test_a_demoted_member_cannot_undo_their_own_write(world):
    # N-1 / A5-09: undo checks the initiator's current role, as approval does.
    operation = _approve(
        world, _write(world, "doc_update", document_id=world["own"].id, name="新名字")
    )
    member = (
        world["db"]
        .query(CompanyMember)
        .filter_by(company_id=world["company"].id, user_id=world["analyst"].id)
        .one()
    )
    member.role = "viewer"
    world["db"].flush()

    with pytest.raises(service.WriteForbidden):
        _undo(world, operation)
    assert world["own"].name == "新名字"


def test_undo_of_an_import_refuses_when_the_document_was_edited_after(world):
    # Review #2058: undo_ingest lacked the N-1 check undo_document_update has.
    operation = _approve(
        world, _write(world, "doc_ingest", file_name="新制度.txt", min_view_role="any")
    )
    document = world["db"].get(Documents, operation.result["document_id"])
    document.name = "后来改的名字"
    world["db"].flush()

    with pytest.raises(service.WriteConflict):
        _undo(world, operation)
    assert document.retired_at is None


def test_undo_of_an_untouched_import_retires_it(world):
    operation = _approve(
        world, _write(world, "doc_ingest", file_name="新制度.txt", min_view_role="any")
    )
    _undo(world, operation)
    document = world["db"].get(Documents, operation.result["document_id"])
    assert document.retired_at is not None


# --- N-4: restoring a retired document ----------------------------------------


def _admin_write(world, tool, **arguments):
    return service.propose(
        world["db"],
        company_id=world["company"].id,
        task_id=None,
        actor_id=world["admin"].id,
        definition=default_registry().get(tool),
        arguments=arguments,
        key_extra=f"test-{tool}-{arguments}",
    )


def _admin_undo(world, operation):
    return service.undo(
        world["db"],
        operation_id=operation.id,
        company_id=world["company"].id,
        actor_id=world["admin"].id,
        actor_role="admin",
    )


def _retired(world, document):
    _approve(
        world,
        _admin_write(world, "doc_retire", document_id=document.id, reason="下线"),
    )
    assert document.retired_at is not None
    return document


def test_an_admin_restores_a_retired_document(world):
    own = _retired(world, world["own"])
    restored = _approve(
        world, _admin_write(world, "doc_restore", document_id=own.id, reason="误下线")
    )
    assert restored.status == "applied" and own.retired_at is None


def test_an_analyst_cannot_restore(world):
    own = _retired(world, world["own"])
    operation = _approve(
        world, _write(world, "doc_restore", document_id=own.id, reason="误下线")
    )
    assert (operation.status, operation.error_code) == (
        "failed",
        "document_not_writable",
    )
    assert own.retired_at is not None


def test_a_replaced_version_cannot_be_restored(world):
    own = _retired(world, world["own"])
    own.superseded_by_document_id = world["others"].id
    own.effective_to = date(2025, 12, 31)  # a replaced version always has an end
    world["db"].flush()
    operation = _approve(
        world, _admin_write(world, "doc_restore", document_id=own.id, reason="r")
    )
    assert operation.error_code == "document_superseded"


def test_undoing_a_restore_refuses_after_the_document_changed(world):
    own = _retired(world, world["own"])
    restored = _approve(
        world, _admin_write(world, "doc_restore", document_id=own.id, reason="r")
    )
    own.name = "恢复后改过的名字"
    world["db"].flush()
    with pytest.raises(service.WriteConflict):
        _admin_undo(world, restored)
    assert own.retired_at is None


def test_undoing_a_retire_refuses_once_the_document_is_back(world):
    # Review #2081: undo_retire had no N-1 check.
    own = world["own"]
    retired = _approve(
        world, _admin_write(world, "doc_retire", document_id=own.id, reason="下线")
    )
    own.retired_at = None  # restored another way meanwhile
    world["db"].flush()
    with pytest.raises(service.WriteConflict):
        _admin_undo(world, retired)


def test_doc_update_input_schema_strips_invisible_chars_from_name() -> None:
    from app.modules.runtime.schemas import DocUpdateInputSchema
    from pydantic import ValidationError

    longest = "名" * 255
    parsed = DocUpdateInputSchema(document_id=1, name=f"\ufeff{longest}\u200b\u3164")
    assert parsed.name == longest

    kept_none = DocUpdateInputSchema(document_id=1, document_kind="制度")
    assert kept_none.name is None

    with pytest.raises(ValidationError):
        DocUpdateInputSchema(document_id=1, name="\u200b\u3164\u2800")
