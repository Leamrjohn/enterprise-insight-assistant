"""Integration tests for report feedback submission (N7)."""

from app.db.session import set_tenant_scope
from app.modules.conversations.repository import (
    create_conversation,
    create_message,
)
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reviews.models import ReviewRequest
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes import feedback_snapshot
from app.modules.runtime.writes import service as writes_service
from app.modules.runtime.writes.models import WriteOperation
from app.modules.runtime.writes.platform_models import (
    ReportFeedback,
    ReportFeedbackSnapshot,
)
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.models import AnalysisTask
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session


def _make_company_and_member(
    db_session: Session, user: User, *, name: str = "feedback-co", role: str = "analyst"
) -> tuple[Company, CompanyMember]:
    company = Company(name=name)
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    member = CompanyMember(
        company_id=company.id,
        user_id=user.id,
        role=role,
        status="approved",
    )
    db_session.add(member)
    db_session.flush()
    return company, member


def _make_task(
    db_session: Session,
    *,
    company: Company,
    user: User,
    status: str = "completed",
    report: dict | None = None,
    report_draft: dict | None = None,
) -> tuple[int, AnalysisTask]:
    conv = create_conversation(
        db_session,
        user_id=user.id,
        company_id=company.id,
        title="反馈测试会话",
    )
    result_data: dict = {}
    if report is not None:
        result_data["report"] = report
    if report_draft is not None:
        result_data["report_draft"] = report_draft
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        conversation_id=conv.id,
        question="华东区 6 月销售额是多少？",
        status=status,
        stage="completed" if status in {"completed", "partial"} else "planning",
        result_data=result_data or None,
    )
    db_session.add(task)
    db_session.flush()
    create_message(
        db_session,
        conversation_id=conv.id,
        role="assistant",
        content="分析完成",
        status=status,
        analysis_task_id=task.id,
    )
    db_session.flush()
    return conv.id, task


_VALID_REPORT = {
    "executive_summary": "华东区销售额为 100 万元。",
    "confirmed_facts": [{"statement": "华东区销售额为 100 万元。"}],
    "document_citations": [],
    "limitations": [],
}


def test_submit_useful_and_error_feedback_links_to_task(
    client: TestClient, db_session: Session, test_user: User
) -> None:
    company, _ = _make_company_and_member(db_session, test_user)
    conv_id, task = _make_task(
        db_session, company=company, user=test_user, report=_VALID_REPORT
    )

    useful = client.post(
        f"/conversations/{conv_id}/tasks/{task.id}/feedback",
        json={"kind": "useful"},
    )
    wrong = client.post(
        f"/conversations/{conv_id}/tasks/{task.id}/feedback",
        json={"kind": "wrong_number", "comment": "华东区金额与台账不符"},
    )

    assert useful.status_code == 200
    assert wrong.status_code == 200
    u_body = useful.json()
    w_body = wrong.json()
    assert u_body["task_id"] == task.id
    assert w_body["task_id"] == task.id
    assert w_body["feedback_id"] != u_body["feedback_id"]

    row = db_session.get(ReportFeedback, w_body["feedback_id"])
    assert row is not None
    assert (row.company_id, row.user_id, row.task_id, row.kind, row.comment) == (
        company.id,
        test_user.id,
        task.id,
        "wrong_number",
        "华东区金额与台账不符",
    )


def test_same_user_clicking_twice_creates_only_one_feedback(
    client: TestClient, db_session: Session, test_user: User
) -> None:
    company, _ = _make_company_and_member(db_session, test_user)
    conv_id, task = _make_task(
        db_session, company=company, user=test_user, report=_VALID_REPORT
    )
    url = f"/conversations/{conv_id}/tasks/{task.id}/feedback"

    first = client.post(url, json={"kind": "useful", "comment": ""})
    second = client.post(url, json={"kind": "useful", "comment": ""})

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["write_operation_id"] == first.json()["write_operation_id"]
    assert second.json()["feedback_id"] == first.json()["feedback_id"]
    assert db_session.query(ReportFeedback).count() == 1
    assert db_session.query(WriteOperation).count() == 1


def test_two_users_same_feedback_on_same_task_keep_two_rows(
    db_session: Session, test_user: User
) -> None:
    company, _ = _make_company_and_member(db_session, test_user)
    colleague = User(name="colleague", api_key="colleague-feedback-key")
    db_session.add(colleague)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=company.id,
            user_id=colleague.id,
            role="analyst",
            status="approved",
        )
    )
    db_session.flush()
    _conv_id, task = _make_task(
        db_session, company=company, user=test_user, report=_VALID_REPORT
    )

    definition = default_registry().get("feedback_submit")
    assert definition is not None
    op_a = writes_service.propose(
        db_session,
        company_id=company.id,
        task_id=task.id,
        actor_id=test_user.id,
        definition=definition,
        arguments={"task_id": task.id, "kind": "useful", "comment": ""},
        key_extra=f"user:{test_user.id}",
    )
    op_b = writes_service.propose(
        db_session,
        company_id=company.id,
        task_id=task.id,
        actor_id=colleague.id,
        definition=definition,
        arguments={"task_id": task.id, "kind": "useful", "comment": ""},
        key_extra=f"user:{colleague.id}",
    )

    assert op_a.status == op_b.status == "applied"
    assert op_a.id != op_b.id
    rows = (
        db_session.query(ReportFeedback)
        .filter(ReportFeedback.task_id == task.id)
        .order_by(ReportFeedback.id)
        .all()
    )
    assert [(r.user_id, r.task_id) for r in rows] == [
        (test_user.id, task.id),
        (colleague.id, task.id),
    ]


def test_cross_company_and_other_users_task_are_rejected(
    client: TestClient, db_session: Session, test_user: User
) -> None:
    my_company, _ = _make_company_and_member(db_session, test_user, name="my-co")
    same_co_other = User(name="same-co-other", api_key="same-co-other-key")
    other_user = User(name="other-co-user", api_key="other-co-user-key")
    db_session.add_all([same_co_other, other_user])
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=my_company.id,
            user_id=same_co_other.id,
            role="analyst",
            status="approved",
        )
    )
    other_company = Company(name="other-co")
    db_session.add(other_company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=other_company.id,
            user_id=other_user.id,
            role="analyst",
            status="approved",
        )
    )
    db_session.flush()

    same_co_conv_id, same_co_task = _make_task(
        db_session, company=my_company, user=same_co_other, report=_VALID_REPORT
    )
    set_tenant_scope(db_session, other_company.id)
    other_conv_id, other_task = _make_task(
        db_session, company=other_company, user=other_user, report=_VALID_REPORT
    )
    set_tenant_scope(db_session, my_company.id)

    res_same_co = client.post(
        f"/conversations/{same_co_conv_id}/tasks/{same_co_task.id}/feedback",
        json={"kind": "useful"},
    )
    res_cross_co = client.post(
        f"/conversations/{other_conv_id}/tasks/{other_task.id}/feedback",
        json={"kind": "useful"},
    )

    assert res_same_co.status_code == 404
    assert res_cross_co.status_code == 404
    assert db_session.query(ReportFeedback).count() == 0
    assert db_session.query(WriteOperation).count() == 0


def test_unfinished_awaiting_review_and_rejected_tasks_are_rejected(
    client: TestClient, db_session: Session, test_user: User
) -> None:
    company, _ = _make_company_and_member(db_session, test_user)
    running_conv, running_task = _make_task(
        db_session, company=company, user=test_user, status="running"
    )
    review_conv, review_task = _make_task(
        db_session,
        company=company,
        user=test_user,
        status="awaiting_review",
        report=None,
        report_draft=_VALID_REPORT,
    )
    incomplete_conv, incomplete_task = _make_task(
        db_session,
        company=company,
        user=test_user,
        status="incomplete",
        report={**_VALID_REPORT, "confirmed_facts": []},
    )
    rejected_conv, rejected_task = _make_task(
        db_session,
        company=company,
        user=test_user,
        status="partial",
        report=None,
        report_draft=_VALID_REPORT,
    )
    db_session.add(
        ReviewRequest(
            task_id=rejected_task.id,
            company_id=company.id,
            status="rejected",
            reason_code="review_policy_strict",
            decision_note="证据不足",
        )
    )
    db_session.flush()

    for conv_id, task_id in [
        (running_conv, running_task.id),
        (review_conv, review_task.id),
        (incomplete_conv, incomplete_task.id),
        (rejected_conv, rejected_task.id),
    ]:
        res = client.post(
            f"/conversations/{conv_id}/tasks/{task_id}/feedback",
            json={"kind": "useful"},
        )
        assert res.status_code == 409

    assert db_session.query(ReportFeedback).count() == 0
    assert db_session.query(WriteOperation).count() == 0


def test_downgraded_role_cannot_feedback_restricted_doc_but_viewer_can_on_public_doc(
    client: TestClient, db_session: Session, test_user: User
) -> None:
    company, member = _make_company_and_member(db_session, test_user, role="admin")
    admin_doc = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="高管制度",
        content="内部规则",
        source="manual",
        status="completed",
        min_view_role="admin",
    )
    public_doc = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="公开制度",
        content="公开规则",
        source="manual",
        status="completed",
        min_view_role="any",
    )
    db_session.add_all([admin_doc, public_doc])
    db_session.flush()

    restricted_conv, restricted_task = _make_task(
        db_session,
        company=company,
        user=test_user,
        report={
            **_VALID_REPORT,
            "document_citations": [
                {"chunk_id": 1, "document_id": admin_doc.id, "excerpt": "内部规则"}
            ],
        },
    )
    public_conv, public_task = _make_task(
        db_session,
        company=company,
        user=test_user,
        status="partial",
        report={
            **_VALID_REPORT,
            "document_citations": [
                {"chunk_id": 2, "document_id": public_doc.id, "excerpt": "公开规则"}
            ],
        },
    )

    member.role = "viewer"
    db_session.flush()

    denied = client.post(
        f"/conversations/{restricted_conv}/tasks/{restricted_task.id}/feedback",
        json={"kind": "useful"},
    )
    assert denied.status_code == 403
    assert db_session.query(ReportFeedback).count() == 0
    assert db_session.query(WriteOperation).count() == 0

    allowed = client.post(
        f"/conversations/{public_conv}/tasks/{public_task.id}/feedback",
        json={"kind": "other", "comment": "引用完整"},
    )
    assert allowed.status_code == 200
    assert db_session.query(ReportFeedback).count() == 1


def test_undone_feedback_returns_conflict_not_stale_success(
    client: TestClient, db_session: Session, test_user: User
) -> None:
    company, _ = _make_company_and_member(db_session, test_user)
    conv_id, task = _make_task(
        db_session, company=company, user=test_user, report=_VALID_REPORT
    )
    url = f"/conversations/{conv_id}/tasks/{task.id}/feedback"

    created = client.post(url, json={"kind": "useful", "comment": ""})
    assert created.status_code == 200

    writes_service.undo(
        db_session,
        operation_id=created.json()["write_operation_id"],
        company_id=company.id,
        actor_id=test_user.id,
        actor_role="analyst",
    )
    db_session.flush()

    reused = client.post(url, json={"kind": "useful", "comment": ""})
    assert reused.status_code == 409


def test_validation_rejects_forged_fields_long_comment_and_strips_invisible(
    client: TestClient, db_session: Session, test_user: User
) -> None:
    company, _ = _make_company_and_member(db_session, test_user)
    conv_id, task = _make_task(
        db_session, company=company, user=test_user, report=_VALID_REPORT
    )
    url = f"/conversations/{conv_id}/tasks/{task.id}/feedback"

    forged = client.post(
        url, json={"kind": "useful", "user_id": test_user.id + 1, "company_id": 999}
    )
    too_long = client.post(url, json={"kind": "other", "comment": "字" * 501})
    bad_kind = client.post(url, json={"kind": "invalid_kind"})
    cleaned = client.post(
        url, json={"kind": "wrong_citation", "comment": " \u200b引用年份不对\u200d "}
    )

    assert forged.status_code == 422
    assert too_long.status_code == 422
    assert bad_kind.status_code == 422
    assert cleaned.status_code == 200
    assert cleaned.json()["comment"] == "引用年份不对"


def test_snapshot_shared_across_entrypoints_idempotent_rls_and_trace_exposure(
    client: TestClient, db_session: Session, test_user: User
) -> None:
    company, _ = _make_company_and_member(db_session, test_user)
    conv_id, task = _make_task(
        db_session,
        company=company,
        user=test_user,
        report={
            "executive_summary": "华东区销售额为 100 万元。",
            "confirmed_facts": [
                {
                    "fact_id": "f1",
                    "statement": "华东区销售额为 100 万元。",
                    "data_evidence_ids": ["ev-1"],
                }
            ],
            "document_citations": [],
            "limitations": [],
            "data_evidence": [
                {
                    "evidence_id": "ev-1",
                    "purpose": "华东销售",
                    "columns": ["region", "sales"],
                    "rows": [["华东", 888888]],
                }
            ],
        },
    )
    trace_id = "fedcba9876543210fedcba9876543210"
    task.trace_context = f"00-{trace_id}-0123456789abcdef-01"
    task.config_snapshot_hash = "cfg-sha-256"
    task.config_snapshot = {"version": 1, "values": {"password": 12345}}
    db_session.add(
        ModelCallRecord(
            task_id=task.id,
            node_name="workflow",
            provider="deepseek",
            model_name="deepseek-chat",
            prompt_version="prompts@1122334455667788",
            pricing_key="deepseek:deepseek-chat",
            prompt_tokens=321,
            completion_tokens=45,
            result_category="success",
            resource_usage={
                "served_model": "deepseek-chat",
                "prompt_cache_hit_tokens": 200,
                "api_key": 654321,
            },
        )
    )
    db_session.flush()

    # ConversationTaskOut exposes trace_id for frontend copy button.
    task_resp = client.get(f"/conversations/{conv_id}/tasks/{task.id}")
    assert task_resp.status_code == 200
    assert task_resp.json()["trace_id"] == trace_id

    # Entrypoint 1: HTTP API + duplicate replay uses ON CONFLICT DO NOTHING.
    api_url = f"/conversations/{conv_id}/tasks/{task.id}/feedback"
    r1 = client.post(api_url, json={"kind": "useful", "comment": ""})
    r2 = client.post(api_url, json={"kind": "useful", "comment": ""})
    assert r1.status_code == 200
    assert r2.status_code == 200
    fb_id = r1.json()["feedback_id"]
    assert r2.json()["feedback_id"] == fb_id
    assert r1.json()["trace_id"] == trace_id

    snap = (
        db_session.query(ReportFeedbackSnapshot)
        .filter(ReportFeedbackSnapshot.feedback_id == fb_id)
        .one()
    )
    assert snap.trace_id == trace_id
    assert snap.status == "active"
    assert snap.payload["task"]["config_snapshot"]["values"]["password"] == "[REDACTED]"
    assert snap.payload["model_calls"][0]["prompt_tokens"] == 321
    assert snap.payload["model_calls"][0]["pricing_key"] == "deepseek:deepseek-chat"
    assert (
        snap.payload["model_calls"][0]["resource_usage"]["prompt_cache_hit_tokens"]
        == 200
    )
    assert snap.payload["model_calls"][0]["resource_usage"]["api_key"] == "[REDACTED]"
    assert "888888" not in str(snap.payload)

    # Direct repeat write_feedback_snapshot hits ON CONFLICT DO NOTHING cleanly.
    assert (
        feedback_snapshot.write_feedback_snapshot(
            db_session,
            feedback_id=fb_id,
            company_id=company.id,
            user_id=test_user.id,
            conversation_id=conv_id,
            task_id=task.id,
            trace_id=trace_id,
            build_payload=lambda: {"duplicate": True},
        )
        is True
    )
    assert (
        db_session.query(ReportFeedbackSnapshot)
        .filter(ReportFeedbackSnapshot.feedback_id == fb_id)
        .count()
        == 1
    )

    # Entrypoint 2: Agent tool feedback_submit shares snapshot & metadata binding.
    definition = default_registry().get("feedback_submit")
    assert definition is not None
    op_tool = writes_service.propose(
        db_session,
        company_id=company.id,
        task_id=task.id,
        actor_id=test_user.id,
        definition=definition,
        arguments={"task_id": task.id, "kind": "wrong_number", "comment": "工具上报"},
    )
    assert op_tool.status == "applied"
    tool_fb_id = op_tool.result["feedback_id"]
    tool_fb = db_session.get(ReportFeedback, tool_fb_id)
    assert tool_fb is not None
    assert (
        tool_fb.trace_id,
        tool_fb.prompt_set_version,
        tool_fb.config_snapshot_hash,
    ) == (trace_id, "prompts@1122334455667788", "cfg-sha-256")
    tool_snap = (
        db_session.query(ReportFeedbackSnapshot)
        .filter(ReportFeedbackSnapshot.feedback_id == tool_fb_id)
        .one()
    )
    assert tool_snap.status == "active"

    # Undo soft-marks snapshot without physical delete.
    writes_service.undo(
        db_session,
        operation_id=op_tool.id,
        company_id=company.id,
        actor_id=test_user.id,
        actor_role="analyst",
    )
    db_session.refresh(tool_snap)
    assert tool_snap.status == "undone"
    assert tool_snap.undone_at is not None

    # Force RLS enabled and enforces tenant isolation.
    rls_row = db_session.execute(
        text(
            "SELECT relrowsecurity, relforcerowsecurity "
            "FROM pg_class WHERE relname = 'report_feedback_snapshots'"
        )
    ).one()
    assert tuple(rls_row) == (True, True)
    other_company = Company(name="other-snapshot-co")
    db_session.add(other_company)
    db_session.flush()
    set_tenant_scope(db_session, other_company.id)
    assert db_session.query(ReportFeedbackSnapshot).count() == 0
    set_tenant_scope(db_session, company.id)


def test_snapshot_failure_is_isolated_by_savepoint_in_api(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    company, _ = _make_company_and_member(db_session, test_user)
    conv_id, task = _make_task(
        db_session, company=company, user=test_user, report=_VALID_REPORT
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("snapshot storage error")

    monkeypatch.setattr(feedback_snapshot, "pg_insert", _boom)

    res = client.post(
        f"/conversations/{conv_id}/tasks/{task.id}/feedback",
        json={"kind": "useful"},
    )

    assert res.status_code == 200
    fb_id = res.json()["feedback_id"]
    assert db_session.get(ReportFeedback, fb_id) is not None
    assert (
        db_session.query(ReportFeedbackSnapshot)
        .filter(ReportFeedbackSnapshot.feedback_id == fb_id)
        .count()
        == 0
    )


def test_snapshot_build_sql_error_is_isolated_by_savepoint_on_first_submit_and_replay(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    from app.tool_service import writes as tool_writes

    company, _ = _make_company_and_member(db_session, test_user)
    conv_id, task = _make_task(
        db_session, company=company, user=test_user, report=_VALID_REPORT
    )
    api_url = f"/conversations/{conv_id}/tasks/{task.id}/feedback"

    def _sql_div_zero(db: Session, *, task: AnalysisTask, feedback: ReportFeedback):
        db.execute(text("SELECT 1/0"))
        return {}

    monkeypatch.setattr(tool_writes, "build_feedback_snapshot_payload", _sql_div_zero)

    # First submit: real SQL error during payload assembly must stay inside SAVEPOINT.
    r1 = client.post(api_url, json={"kind": "useful"})
    assert r1.status_code == 200
    fb_id = r1.json()["feedback_id"]
    assert (
        db_session.query(ReportFeedback).filter(ReportFeedback.id == fb_id).count() == 1
    )
    assert (
        db_session.query(ReportFeedbackSnapshot)
        .filter(ReportFeedbackSnapshot.feedback_id == fb_id)
        .count()
        == 0
    )

    # Replay while snapshot is still missing and assembly still fails with real SQL error.
    r2 = client.post(api_url, json={"kind": "useful"})
    assert r2.status_code == 200
    assert r2.json()["feedback_id"] == fb_id
    assert (
        db_session.query(ReportFeedbackSnapshot)
        .filter(ReportFeedbackSnapshot.feedback_id == fb_id)
        .count()
        == 0
    )


def test_snapshot_replay_after_success_skips_rebuild_even_when_builder_breaks(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    from app.tool_service import writes as tool_writes

    company, _ = _make_company_and_member(db_session, test_user)
    conv_id, task = _make_task(
        db_session, company=company, user=test_user, report=_VALID_REPORT
    )
    api_url = f"/conversations/{conv_id}/tasks/{task.id}/feedback"

    r1 = client.post(api_url, json={"kind": "useful"})
    assert r1.status_code == 200
    fb_id = r1.json()["feedback_id"]
    assert (
        db_session.query(ReportFeedbackSnapshot)
        .filter(ReportFeedbackSnapshot.feedback_id == fb_id)
        .count()
        == 1
    )

    called = False

    def _sql_div_zero(db: Session, *, task: AnalysisTask, feedback: ReportFeedback):
        nonlocal called
        called = True
        db.execute(text("SELECT 1/0"))
        return {}

    monkeypatch.setattr(tool_writes, "build_feedback_snapshot_payload", _sql_div_zero)

    r2 = client.post(api_url, json={"kind": "useful"})
    assert r2.status_code == 200
    assert r2.json()["feedback_id"] == fb_id
    assert called is False
