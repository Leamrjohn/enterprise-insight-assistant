"""A report may drop its citations and still carry what the review model wrote
after reading the documents; who may read it must not depend on the citations."""

from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.session import set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.memory.api import (
    MemoryAuditOut,
    MemoryOut,
    list_memories,
    list_memory_audit,
)
from app.modules.memory.service import (
    flag_memories_from_model,
    select_planner_memories,
)
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reporting import reviewer_agent
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reviews.service import reviewer_may_see
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from app.modules.workflow.orchestration.nodes import reviewer as reviewer_nodes
from app.modules.workflow.orchestration.nodes.reviewer import reviewer_node
from app.modules.workflow.orchestration.nodes.smart_router import smart_router_node
from app.tool_service.history import report_export, report_readable_by
from sqlalchemy import func

SECRET = "计划裁撤华东仓"
FACTS = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}


@pytest.fixture
def world(db_session, test_user, monkeypatch):
    """An owner asks; an admin colleague may not read the owners-only document."""
    company = Company(name="uncited")
    colleague = User(name="colleague", api_key="uncited-colleague-key")
    db_session.add_all([company, colleague])
    db_session.flush()
    for user, role in ((test_user, "owner"), (colleague, "admin")):
        db_session.add(
            CompanyMember(
                company_id=company.id, user_id=user.id, role=role, status="approved"
            )
        )
    set_tenant_scope(db_session, company.id)

    def document(name: str, min_view_role: str, content: str) -> dict:
        row = Documents(
            uploaded_by_user_id=test_user.id,
            company_id=company.id,
            name=name,
            source="test",
            status="completed",
            min_view_role=min_view_role,
        )
        db_session.add(row)
        db_session.flush()
        chunk = DocumentChunk(
            document_id=row.id,
            company_id=company.id,
            chunk_index=0,
            content=content,
            token_count=3,
        )
        db_session.add(chunk)
        db_session.flush()
        return {
            "chunk_id": chunk.id,
            "document_id": row.id,
            "content": content,
            "score": 0.9,
        }

    def save(knowledge, *, review, scope, data=FACTS, policy="off", kind="cause"):
        """A task that went through the real Reviewer, router and saving."""
        company.review_policy = policy

        class Reviewer:
            def review_evidence(self, **_kwargs):
                return EvidenceSemanticReview.model_validate(review)

        monkeypatch.setattr(reviewer_agent, "SemanticReviewService", Reviewer)
        # It opens its own session, which cannot see this uncommitted test data.
        monkeypatch.setattr(
            reviewer_nodes, "validate_citations", lambda *_a, **_k: (True, [])
        )
        task = AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="销售额为什么下降？",
            status="queued",
            stage="queued",
        )
        db_session.add(task)
        db_session.flush()
        for evidence in scope:
            db_session.add(
                AnalysisTaskDocument(
                    task_id=task.id, document_id=evidence["document_id"]
                )
            )
        db_session.commit()
        execution = claim_execution(
            db_session, task_id=task.id, celery_task_id="c", worker_id="w"
        )
        state = {
            "question": task.question,
            "user_id": test_user.id,
            "company_id": company.id,
            "plan": {
                "action": "analyze",
                "route": "hybrid" if data else "knowledge_only",
                "intent": {"kind": kind},
                "requested_output_mode": "report",
            },
            "data_result": data,
            "knowledge_result": knowledge,
            "semantic_review_enabled": review is not None,
        }
        state.update(reviewer_node(state))
        state.update(smart_router_node(state))
        analysis_tasks._save_workflow_result(
            db_session, execution.task, execution, state
        )
        db_session.refresh(task)
        return task

    def readable(task, user) -> bool:
        """Through the door this task's report stands behind."""
        if task.status == "awaiting_review":
            return reviewer_may_see(db_session, task=task, reviewer_id=user.id)
        return report_readable_by(
            db_session, company_id=company.id, actor_id=user.id, task=task
        )

    return SimpleNamespace(
        db=db_session,
        company=company,
        asker=test_user,
        colleague=colleague,
        document=document,
        save=save,
        readable=readable,
    )


def _ready(*evidences):
    return {"status": "ready", "answer": f"{SECRET}。", "evidences": list(evidences)}


def _review(verdict="partial", **fields):
    return {
        "verdict": verdict,
        "reason": f"资料写明{SECRET}，但未说明与销售额的关系。",
        "limitations": [f"{SECRET}的时间未写明。"],
        **fields,
    }


def _limits(report) -> str:
    return "".join(item["message"] for item in report["limitations"])


@pytest.mark.parametrize("verdict", ["partial", "unsupported"])
def test_a_report_that_lost_its_citations_stays_closed(world, verdict):
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    task = world.save(_ready(secret), review=_review(verdict), scope=[secret])
    report = task.result_data["report"]
    assert report["document_citations"] == [] and SECRET in _limits(report)

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)
    context = SimpleNamespace(company_id=world.company.id, actor_id=world.colleague.id)
    exported = report_export(world.db, context, {"task_id": task.id})
    assert getattr(exported, "success", True) is False


def test_a_draft_that_lost_its_citations_stays_closed(world):
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    task = world.save(_ready(secret), review=_review(), scope=[secret], policy="strict")
    draft = task.result_data["report_draft"]
    assert task.status == "awaiting_review"
    assert draft["document_citations"] == [] and SECRET in _limits(draft)

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_a_dropped_citation_counts_beside_a_kept_one(world):
    shared = world.document("shared", "any", "客户减少采购。")
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    task = world.save(
        {**_ready(shared, secret), "answer": "客户减少采购。"},
        review=_review(supported_document_chunk_ids=[shared["chunk_id"]]),
        scope=[shared, secret],
        data=None,
        kind="document_question",
    )
    report = task.result_data["report"]
    cited = [item["chunk_id"] for item in report["document_citations"]]
    assert cited == [shared["chunk_id"]] and SECRET in _limits(report)

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


@pytest.mark.parametrize("policy", ["off", "strict"])
@pytest.mark.parametrize("cites_shared", [False, True])
def test_a_sentence_without_a_citation_counts_too(world, policy, cites_shared):
    # The support check keeps sentences about limits uncited: no evidence row
    # names the document they came from, yet the review model reads them.
    shared = world.document("shared", "any", "客户减少采购。")
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    uncited = f"资料没有写明{SECRET}的时间。"
    if cites_shared:
        knowledge = {**_ready(shared), "answer": f"客户减少采购。{uncited}"}
    else:
        knowledge = {
            "status": "insufficient_evidence",
            "answer": uncited,
            "evidences": [],
            "error_code": "knowledge_no_supported_claim",
        }
    task = world.save(
        knowledge, review=_review(), scope=[shared, secret], policy=policy
    )
    report = task.result_data.get("report") or task.result_data["report_draft"]
    assert report["document_citations"] == [] and SECRET in _limits(report)

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_documents_read_by_the_action_loop_count_without_a_document_answer(world):
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    data = {**FACTS, "attempts": {"action_loop": {"searches": 1}}}
    task = world.save(None, review=_review(), scope=[secret], data=data)

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_a_memory_does_not_repeat_what_the_review_wrote(world):
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    task = world.save(_ready(secret), review=_review(), scope=[secret])
    context = SimpleNamespace(company=world.company, user=world.colleague, role="admin")
    (row,) = list_memories(status=None, limit=50, context=context, db=world.db)
    shown = MemoryOut.model_validate(row).content
    assert row.source_task_id == task.id and shown["confirmed_facts"]
    assert SECRET not in str(shown)
    # Limitations that code wrote stay.
    assert "citation_relevance_unverified" in str(shown)

    memories, _manifest = select_planner_memories(
        world.db,
        company_id=world.company.id,
        user_id=world.asker.id,
        question=task.question,
        limit=5,
        record_use=False,
    )
    assert memories and SECRET not in str(memories)


def test_a_memory_audit_does_not_repeat_the_model_reason(world):
    # The reason comes from the same review output as the limitations.
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    world.save(_ready(secret), review=_review(), scope=[secret])
    context = SimpleNamespace(company=world.company, user=world.colleague, role="admin")
    (row,) = list_memories(status=None, limit=50, context=context, db=world.db)
    flag_memories_from_model(
        world.db,
        company_id=world.company.id,
        flags=[{"memory_id": row.id, "reason": f"资料写明{SECRET}。"}],
        allowed_ids={row.id},
    )
    world.db.flush()
    events = list_memory_audit(row.id, context=context, db=world.db)
    audit = [MemoryAuditOut.model_validate(event) for event in events]
    assert "model_suspected" in [event.action for event in audit]
    assert SECRET not in str(audit)


def test_the_asker_keeps_a_report_whose_dropped_source_was_retired(world):
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    task = world.save(_ready(secret), review=_review(), scope=[secret])
    world.db.get(Documents, secret["document_id"]).retired_at = func.now()
    world.db.flush()

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


@pytest.mark.parametrize(
    "knowledge",
    [
        None,
        {
            "status": "insufficient_evidence",
            "answer": "无法回答：资料不足",
            "evidences": [],
            "error_code": "insufficient_evidence",
        },
    ],
    ids=["data-only", "nothing-found"],
)
def test_a_report_no_document_reached_stays_open(world, knowledge):
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    review = {"verdict": "partial", "reason": "没有原因资料。", "limitations": []}
    task = world.save(knowledge, review=review, scope=[secret])

    assert world.readable(task, world.colleague)
