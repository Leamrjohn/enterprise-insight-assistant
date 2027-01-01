"""T11c: report_save and feedback_submit through the T13 write framework."""

import pytest
from app.db.session import set_tenant_scope
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes import service
from app.modules.runtime.writes.platform_models import (
    ReportFeedback,
    ReportFeedbackSnapshot,
    SavedReport,
)
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.models import AnalysisTask
from app.tool_service.writes import register_platform_writes


@pytest.fixture
def world(db_session):
    register_platform_writes()
    user = User(name="platform-writer", api_key="platform-writer-key")
    company = Company(name="platform-write-company")
    db_session.add_all([user, company])
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add(
        CompanyMember(company_id=company.id, user_id=user.id, role="analyst")
    )
    finished = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="华东八月销售",
        status="completed",
        stage="completed",
        trace_context="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
        config_snapshot_hash="hash-finished-1",
        result_data={"report": {"document_citations": []}},
    )
    unfinished = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="还在跑",
        status="running",
        stage="querying_data",
    )
    current = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="把华东那份报告收藏一下",
        status="running",
        stage="planning",
    )
    db_session.add_all([finished, unfinished, current])
    db_session.flush()
    return {
        "user": user,
        "company": company,
        "finished": finished,
        "unfinished": unfinished,
        "current": current,
    }


def _write(db, world, tool, *, from_task=None, **arguments):
    return service.propose(
        db,
        company_id=world["company"].id,
        task_id=(from_task or world["current"]).id,
        actor_id=world["user"].id,
        definition=default_registry().get(tool),
        arguments=arguments,
    )


def _live(db, model):
    return db.query(model).filter(model.deleted_at.is_(None)).count()


def test_save_applies_at_once_and_a_repeat_writes_nothing(db_session, world):
    first = _write(
        db_session, world, "report_save", task_id=world["finished"].id, title="华东"
    )
    again = _write(
        db_session, world, "report_save", task_id=world["finished"].id, title="华东"
    )

    assert first.id == again.id
    assert first.status == "applied"
    assert first.result == {
        "saved_report_id": first.result["saved_report_id"],
        "already_saved": False,
    }
    assert _live(db_session, SavedReport) == 1


def test_saving_the_same_report_from_another_task_keeps_one_row(db_session, world):
    _write(db_session, world, "report_save", task_id=world["finished"].id, title="华东")
    later = _write(
        db_session,
        world,
        "report_save",
        from_task=world["unfinished"],
        task_id=world["finished"].id,
        title="又一次",
    )

    assert later.status == "applied"
    assert later.result["already_saved"] is True
    assert _live(db_session, SavedReport) == 1


def test_an_unreadable_report_is_refused_and_nothing_is_written(db_session, world):
    unfinished = _write(
        db_session, world, "report_save", task_id=world["unfinished"].id, title="x"
    )
    missing = _write(
        db_session, world, "feedback_submit", task_id=999_999, kind="useful"
    )

    assert (unfinished.status, unfinished.error_code) == (
        "failed",
        "report_not_readable",
    )
    assert (missing.status, missing.error_code) == ("failed", "report_not_readable")
    assert _live(db_session, SavedReport) == 0
    assert _live(db_session, ReportFeedback) == 0


def test_another_companys_report_is_refused(db_session, world):
    other = Company(name="platform-write-other")
    db_session.add(other)
    db_session.flush()
    world["finished"].company_id = other.id  # the report now belongs elsewhere

    operation = _write(
        db_session, world, "report_save", task_id=world["finished"].id, title="x"
    )

    assert operation.error_code == "report_not_readable"
    assert _live(db_session, SavedReport) == 0


def test_undo_soft_deletes_and_the_report_can_be_saved_again(db_session, world):
    saved = _write(
        db_session, world, "report_save", task_id=world["finished"].id, title="华东"
    )

    service.undo(
        db_session,
        operation_id=saved.id,
        company_id=world["company"].id,
        actor_id=world["user"].id,
        actor_role="analyst",
    )
    again = _write(
        db_session,
        world,
        "report_save",
        from_task=world["unfinished"],
        task_id=world["finished"].id,
        title="重新收藏",
    )

    assert saved.status == "undone"
    assert db_session.query(SavedReport).count() == 2  # the undone row is kept
    assert again.result["already_saved"] is False
    assert _live(db_session, SavedReport) == 1


def test_feedback_is_recorded_and_undo_removes_it(db_session, world):
    db_session.add(
        ModelCallRecord(
            task_id=world["finished"].id,
            node_name="workflow",
            provider="deepseek",
            model_name="deepseek-chat",
            prompt_version="prompts@abcdef0123456789",
            pricing_key="deepseek:deepseek-chat",
            prompt_tokens=100,
            completion_tokens=20,
            result_category="success",
            resource_usage={"prompt_cache_hit_tokens": 40},
        )
    )
    db_session.flush()

    sent = _write(
        db_session,
        world,
        "feedback_submit",
        task_id=world["finished"].id,
        kind="wrong_number",
        comment="华东销售额不对",
    )
    row = db_session.query(ReportFeedback).one()
    snapshot = db_session.query(ReportFeedbackSnapshot).one()

    assert (
        row.trace_id,
        row.prompt_set_version,
        row.config_snapshot_hash,
    ) == (
        "0123456789abcdef0123456789abcdef",
        "prompts@abcdef0123456789",
        "hash-finished-1",
    )
    assert snapshot.feedback_id == row.id
    assert snapshot.status == "active"
    assert snapshot.undone_at is None
    assert snapshot.payload["model_calls"][0]["prompt_tokens"] == 100
    assert (
        snapshot.payload["model_calls"][0]["resource_usage"]["prompt_cache_hit_tokens"]
        == 40
    )

    service.undo(
        db_session,
        operation_id=sent.id,
        company_id=world["company"].id,
        actor_id=world["user"].id,
        actor_role="analyst",
    )
    db_session.refresh(snapshot)

    assert (row.kind, row.comment, row.write_operation_id) == (
        "wrong_number",
        "华东销售额不对",
        sent.id,
    )
    assert _live(db_session, ReportFeedback) == 0
    assert snapshot.status == "undone"
    assert snapshot.undone_at is not None
