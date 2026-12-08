"""R4 M1: the database keeps each company to its own memory rows."""

from datetime import datetime, timedelta, timezone

import pytest
from app.db.session import set_tenant_scope
from app.modules.identity.models import User
from app.modules.memory.models import AnalysisMemory, CoreMemoryBlock, MemoryAuditEvent
from app.modules.memory.sources import MemorySource
from app.modules.organizations.models import Company
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

_MODELS = (AnalysisMemory, MemorySource, MemoryAuditEvent, CoreMemoryBlock)


def _company_with_memory(db, name: str) -> Company:
    company = Company(name=name)
    user = User(name=f"{name}-user", api_key=f"{name}-key")
    db.add_all([company, user])
    db.flush()
    set_tenant_scope(db, company.id)
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="8 月华东销售额",
        status="completed",
        stage="completed",
    )
    db.add(task)
    db.flush()
    source = MemorySource(
        company_id=company.id,
        source_task_id=task.id,
        source_type="validated_report",
        idempotency_key=f"rls:{task.id}",
    )
    db.add(source)
    db.flush()
    memory = AnalysisMemory(
        source_document_ids=[],  # cites no documents (R4 M6)
        company_id=company.id,
        user_id=user.id,
        source_task_id=task.id,
        memory_source_id=source.id,
        memory_type="validated_report_facts",
        content={"confirmed_facts": [{"statement": f"{name} 的结论"}]},
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
    )
    db.add(memory)
    db.flush()
    db.add(
        MemoryAuditEvent(
            company_id=company.id,
            memory_id=memory.id,
            original_memory_id=memory.id,
            action="created",
            actor_kind="system",
        )
    )
    db.add(
        CoreMemoryBlock(
            company_id=company.id,
            user_id=user.id,
            block_key="user_preferences",
            content=f"{name} 默认关注华东区",
            updated_by=user.id,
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
    first = _company_with_memory(db_session, "rls-mem-first")
    second = _company_with_memory(db_session, "rls-mem-second")

    set_tenant_scope(db_session, second.id)
    for model in _MODELS:
        # No company predicate on purpose: RLS is the backstop.
        companies = {row.company_id for row in db_session.query(model).all()}
        assert companies == {second.id}, model.__tablename__
    assert first.id != second.id


def test_no_scope_sees_zero_memory_rows(db_session) -> None:
    _company_with_memory(db_session, "rls-mem-unscoped")

    _clear_scope(db_session)
    for model in _MODELS:
        assert db_session.query(model).count() == 0, model.__tablename__


def test_writing_a_row_for_another_company_is_refused(db_session) -> None:
    first = _company_with_memory(db_session, "rls-mem-writer")
    second = _company_with_memory(db_session, "rls-mem-target")

    set_tenant_scope(db_session, first.id)
    db_session.add(
        MemoryAuditEvent(
            company_id=second.id,
            original_memory_id=0,
            action="created",
            actor_kind="system",
        )
    )
    with pytest.raises(DBAPIError, match="row-level security"):
        db_session.flush()


def test_writing_a_core_memory_block_for_another_company_is_refused(db_session) -> None:
    first = _company_with_memory(db_session, "rls-core-writer")
    second = _company_with_memory(db_session, "rls-core-target")
    target_user = db_session.query(User).filter_by(name="rls-core-target-user").one()

    set_tenant_scope(db_session, first.id)
    db_session.add(
        CoreMemoryBlock(
            company_id=second.id,
            user_id=target_user.id,
            block_key="standing_constraints",
            content="越权写入测试",
            updated_by=target_user.id,
        )
    )
    with pytest.raises(DBAPIError, match="row-level security"):
        db_session.flush()
