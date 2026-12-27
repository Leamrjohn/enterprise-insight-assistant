"""A report may carry words from documents it does not cite: what a model wrote
after reading them.  Who may read it must not depend on the citations."""

from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.exceptions import StructuredOutputError
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput
from app.modules.conversations.models import Conversation
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.input_artifacts.models import InputArtifact, InputArtifactVersion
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
from app.modules.reporting.inference import InferenceDraft
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reviews.api import list_review_requests_endpoint
from app.modules.reviews.service import reviewer_may_see
from app.modules.runtime.tool_runtime import ToolRuntime, ToolRuntimeContext
from app.modules.workflow.audit.events import append_workflow_event
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import (
    AnalysisTask,
    AnalysisTaskDocument,
    AnalysisTaskInputArtifactVersion,
)
from app.modules.workflow.orchestration.nodes import reviewer as reviewer_nodes
from app.modules.workflow.orchestration.nodes.reviewer import reviewer_node
from app.modules.workflow.orchestration.nodes.smart_router import smart_router_node
from app.tool_service.history import (
    report_export,
    report_readable_by,
    report_search,
)
from sqlalchemy import func

SECRET = "计划裁撤华东仓"
FACTS = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}


class _Answers(Tool):
    """A tool that returns what the test says it found."""

    description = "test"
    name = ""

    def __init__(self, name: str, data: dict) -> None:
        self.name = name
        self._data = data

    def execute(self, input: ToolInput) -> ToolOutput:
        return ToolOutput(success=True, data=self._data)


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

    def save(
        knowledge,
        *,
        review,
        scope,
        data=FACTS,
        policy="off",
        kind="cause",
        reads=(),
        written=None,
        conversation=None,
        memories=(),
        manifests=None,
        **plan,
    ):
        """A task that went through the real tool gateway, Reviewer, router and
        saving.  reads: (tool, parameters, data) for each call its models made;
        memories: the tasks whose memories its Planner was given; manifests:
        what the real selection recorded instead."""
        company.review_policy = policy

        class Reviewer:
            def review_evidence(self, **_kwargs):
                if isinstance(review, Exception):
                    raise review
                return EvidenceSemanticReview.model_validate(review)

            def write_inferences(self, **_kwargs):
                return InferenceDraft.model_validate(written)

        monkeypatch.setattr(reviewer_agent, "SemanticReviewService", Reviewer)
        # It opens its own session, which cannot see this uncommitted test data.
        monkeypatch.setattr(
            reviewer_nodes, "validate_citations", lambda *_a, **_k: (True, [])
        )
        settings = get_settings().model_copy(
            update={"inference_writer_enabled": written is not None}
        )
        monkeypatch.setattr(reviewer_nodes, "runtime_settings", lambda: settings)
        task = AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="销售额为什么下降？",
            status="queued",
            stage="queued",
            conversation_id=conversation.id if conversation else None,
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
        runtime = ToolRuntime(
            db=db_session,
            attempt=execution.attempt,
            context=ToolRuntimeContext(
                task_id=task.id,
                company_id=company.id,
                allowed_document_ids=frozenset(e["document_id"] for e in scope),
            ),
        )
        append_workflow_event(
            db_session,
            attempt=execution.attempt,
            company_id=company.id,
            event_type="context_selected",
            details=manifests
            or {
                "planner_memory": {
                    "fragments": [
                        {"source_task_id": source.id, "decision": "selected"}
                        for source in memories
                    ]
                }
            },
        )
        for name, parameters, found in reads:
            answered = runtime.execute(
                _Answers(name, found), ToolInput(parameters=parameters)
            )
            assert answered.success, answered
        state = {
            "question": task.question,
            "user_id": test_user.id,
            "company_id": company.id,
            "plan": {
                "action": "analyze",
                "route": "hybrid" if data else "knowledge_only",
                "intent": {"kind": kind},
                "requested_output_mode": "report",
                **plan,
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

    def searched(*found, status="ready") -> tuple:
        """One document search whose passages the model read."""
        parameters = {
            "question": "销售额为什么下降？",
            "company_id": company.id,
            "document_ids": [evidence["document_id"] for evidence in found],
        }
        return "rag_search", parameters, {"status": status, "evidences": list(found)}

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
        searched=searched,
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


def _memories_of_the_colleague(world) -> list:
    context = SimpleNamespace(company=world.company, user=world.colleague, role="admin")
    return list_memories(status=None, limit=50, context=context, db=world.db)


def test_a_memory_does_not_repeat_what_the_review_wrote(world):
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    task = world.save(_ready(secret), review=_review(), scope=[secret])
    # Only who may read the documents behind it sees the memory at all.
    context = SimpleNamespace(company=world.company, user=world.asker, role="owner")
    (row,) = list_memories(status=None, limit=50, context=context, db=world.db)
    assert _memories_of_the_colleague(world) == []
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
    # Only who may read the documents behind it sees the memory at all.
    context = SimpleNamespace(company=world.company, user=world.asker, role="owner")
    (row,) = list_memories(status=None, limit=50, context=context, db=world.db)
    assert _memories_of_the_colleague(world) == []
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


UNCITED = f"资料没有写明{SECRET}的时间。"
SUPPORTED = {"verdict": "supported", "reason": "资料支持。", "limitations": []}
CAUSE = {**SUPPORTED, "hypothesis_verdict": "supported"}


def _answer(*cited, **attempts):
    """An answer citing some passages, with one sentence that cites none."""
    return {
        "status": "ready",
        "answer": f"客户减少采购。{UNCITED}",
        "evidences": list(cited),
        "attempts": {"support_checked": True, **attempts},
    }


@pytest.fixture
def documents(world):
    shared = world.document("shared", "any", "客户减少采购。")
    secret = world.document("owners-only", "owner", f"{SECRET}。")
    return shared, secret


@pytest.mark.parametrize("policy", ["off", "strict"])
@pytest.mark.parametrize("data", [FACTS, None], ids=["mixed", "documents-only"])
def test_a_passed_review_does_not_open_an_uncited_sentence(
    world, documents, policy, data
):
    shared, secret = documents
    task = world.save(
        _answer(shared),
        review={**CAUSE, "supported_document_chunk_ids": [shared["chunk_id"]]},
        scope=[shared, secret],
        reads=[world.searched(shared, secret)],
        policy=policy,
        data=data,
        kind="cause" if data else "document_question",
    )
    report = task.result_data.get("report") or task.result_data["report_draft"]
    cited = [item["chunk_id"] for item in report["document_citations"]]
    assert cited == [shared["chunk_id"]] and SECRET in str(report)

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_an_answer_kept_without_a_finished_review_stays_closed(world, documents):
    shared, secret = documents
    task = world.save(
        _answer(shared),
        review=StructuredOutputError("复核没有完成"),
        scope=[shared, secret],
        reads=[world.searched(shared, secret)],
        analysis_depth="diagnostic",
    )
    report = task.result_data["report"]
    assert SECRET in report["hypotheses"][0]["statement"]
    assert report["hypotheses"][0]["unverified"]

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_a_cause_written_from_the_whole_answer_stays_closed(
    world, documents, monkeypatch
):
    monkeypatch.setattr(reviewer_agent, "extra_calls_fit", lambda *_a: True)
    shared, secret = documents
    written = {
        "hypotheses": [
            {
                "ref": "H1",
                "statement": f"可能与{SECRET}有关",
                "reasoning": "资料提到此事。",
                "fact_ids": ["fact-1"],
                "citation_chunk_ids": [shared["chunk_id"]],
            }
        ]
    }
    task = world.save(
        _answer(shared),
        review={
            **SUPPORTED,
            "supported_document_chunk_ids": [shared["chunk_id"]],
            "inference_reviews": [{"id": "inference-1", "verdict": "supported"}],
        },
        scope=[shared, secret],
        reads=[world.searched(shared, secret)],
        written=written,
        analysis_depth="diagnostic",
    )
    assert SECRET in str(task.result_data["report"]["hypotheses"])

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_a_partial_mixed_review_that_keeps_citations_still_hides_uncited_secrets(
    world, documents
):
    shared, secret = documents
    task = world.save(
        _answer(shared),
        review={
            **_review("partial"),
            "supported_document_chunk_ids": [shared["chunk_id"]],
        },
        scope=[shared, secret],
        reads=[world.searched(shared, secret)],
        policy="off",
        data=FACTS,
        kind="cause",
    )
    report = task.result_data["report"]
    assert [item["chunk_id"] for item in report["document_citations"]] == [
        shared["chunk_id"]
    ]
    assert SECRET in str(report)

    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_a_report_drawn_from_an_older_report_keeps_its_limits(world, documents):
    shared, secret = documents
    old = world.save(
        _answer(shared),
        review=CAUSE,
        scope=[shared, secret],
        reads=[world.searched(shared, secret)],
    )
    exported = {"task_id": old.id, "question": "q", "text": UNCITED, "truncated": False}
    task = world.save(
        _answer(shared),
        review=CAUSE,
        scope=[shared],
        reads=[
            world.searched(shared),
            ("report_export", {"task_id": old.id}, exported),
        ],
    )
    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_a_report_later_in_the_conversation_keeps_its_limits(world, documents):
    # The Planner reads the earlier answers of the conversation.
    shared, secret = documents
    conversation = Conversation(user_id=world.asker.id, company_id=world.company.id)
    world.db.add(conversation)
    world.db.flush()
    before = world.save(None, review=None, scope=[], conversation=conversation)
    world.save(
        _answer(shared),
        review=CAUSE,
        scope=[shared, secret],
        reads=[world.searched(shared, secret)],
        conversation=conversation,
    )
    after = world.save(None, review=None, scope=[], conversation=conversation)

    assert world.readable(after, world.asker)
    assert not world.readable(after, world.colleague)
    assert world.readable(before, world.colleague)


def test_a_document_in_scope_that_nobody_read_closes_nothing(world, documents):
    shared, secret = documents
    task = world.save(
        _answer(shared),
        review=CAUSE,
        scope=[shared, secret],
        reads=[world.searched(shared)],
    )
    assert world.readable(task, world.colleague)


@pytest.fixture
def drawn(world, documents):
    """Tasks that draw on others, and one that read the owners-only document."""
    shared, secret = documents

    def exported(old) -> tuple:
        found = {"task_id": old.id, "question": "q", "text": "x", "truncated": False}
        return "report_export", {"task_id": old.id}, found

    def data_only(**fields):
        return world.save(None, review=None, scope=[], **fields)

    def conversation():
        row = Conversation(user_id=world.asker.id, company_id=world.company.id)
        world.db.add(row)
        world.db.flush()
        return row

    def forget(task):
        """As a call made before the ids were kept."""
        for call in world.db.query(ToolCallRecord).filter_by(task_id=task.id):
            call.metadata_json = {
                key: value
                for key, value in call.metadata_json.items()
                if key not in ("document_ids", "source_task_ids")
            }
        world.db.flush()

    return SimpleNamespace(
        exported=exported,
        data_only=data_only,
        conversation=conversation,
        forget=forget,
        restricted=world.save(
            _answer(shared),
            review=CAUSE,
            scope=[shared, secret],
            reads=[world.searched(shared, secret)],
            data={
                "status": "ready",
                "evidence": [{"columns": [f"{SECRET}销售额"], "rows": [[7]]}],
            },
        ),
    )


def test_a_colleague_sees_only_the_memories_whose_reading_they_share(world, drawn):
    # A column the model named can repeat a document the report does not cite.
    open_task = drawn.data_only()

    def listed(user, role):
        context = SimpleNamespace(company=world.company, user=user, role=role)
        rows = list_memories(status=None, limit=50, context=context, db=world.db)
        return {row.source_task_id: str(row.content) for row in rows}

    mine = listed(world.asker, "owner")
    assert mine.keys() == {open_task.id, drawn.restricted.id}
    assert SECRET in mine[drawn.restricted.id]
    assert listed(world.colleague, "admin").keys() == {open_task.id}


def test_a_report_planned_with_a_memory_keeps_its_limits(world, drawn):
    closed = drawn.data_only(memories=[drawn.restricted])
    assert world.readable(closed, world.asker)
    assert not world.readable(closed, world.colleague)
    assert world.readable(
        drawn.data_only(memories=[drawn.data_only()]), world.colleague
    )


def test_the_selection_the_planner_really_records_is_followed(world, drawn):
    # The link reads this record by its key names; a renamed key would open it.
    memory = analysis_tasks.select_planning_memory(
        world.db,
        company_id=world.company.id,
        user_id=world.asker.id,
        question="销售额为什么下降？",
        reranker=None,
    )
    used = [m["source_task_id"] for m in memory.planner_memory]
    assert used == [drawn.restricted.id]
    task = drawn.data_only(manifests=memory.manifests)
    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_the_lists_show_what_the_single_check_would(world, drawn):
    open_task = drawn.data_only()
    closed = drawn.data_only(reads=[drawn.exported(drawn.restricted)])
    drafts = [
        world.save(None, review=None, scope=[], policy="strict", **fields)
        for fields in ({}, {"memories": [drawn.restricted]})
    ]
    assert {draft.status for draft in drafts} == {"awaiting_review"}

    def found(user):
        caller = SimpleNamespace(
            company_id=world.company.id, actor_id=user.id, task_id=drafts[0].id
        )
        reports = report_search(world.db, caller, {"query": "销售额为什么下降？"})
        context = SimpleNamespace(company=world.company, user=user)
        queue = list_review_requests_endpoint("pending", context=context, db=world.db)
        return (
            {report["task_id"] for report in reports["reports"]},
            {request.task_id for request in queue},
        )

    assert found(world.colleague) == ({open_task.id}, {drafts[0].id})
    assert found(world.asker) == (
        {open_task.id, closed.id, drawn.restricted.id},
        {draft.id for draft in drafts},
    )


def test_limits_follow_every_link_and_a_circle_ends(world, drawn):
    conversation = drawn.conversation()
    first = drawn.data_only(
        conversation=conversation, reads=[drawn.exported(drawn.restricted)]
    )
    last = drawn.data_only(conversation=conversation)
    assert not world.readable(last, world.colleague)

    # The earlier task also read the later one's report, so each names the other.
    call = world.db.query(ToolCallRecord).filter_by(task_id=first.id).one()
    call.metadata_json = {**call.metadata_json, "source_task_ids": [last.id]}
    world.db.flush()
    assert world.readable(last, world.colleague)


@pytest.mark.parametrize("source", ["gone", "another-company"])
def test_an_earlier_result_nobody_can_check_closes_the_report(world, drawn, source):
    earlier = drawn.data_only()
    task = drawn.data_only(reads=[drawn.exported(earlier)])
    assert world.readable(task, world.colleague)
    if source == "gone":
        call = world.db.query(ToolCallRecord).filter_by(task_id=task.id).one()
        call.metadata_json = {**call.metadata_json, "source_task_ids": [2**31 - 1]}
    else:
        other = Company(name="another")
        world.db.add(other)
        world.db.flush()
        earlier.company_id = other.id
    world.db.flush()
    assert not world.readable(task, world.colleague)


def test_an_attachment_behind_an_earlier_answer_stays_with_its_asker(world, drawn):
    conversation = drawn.conversation()
    earlier = drawn.data_only(conversation=conversation)
    task = drawn.data_only(conversation=conversation)
    assert world.readable(task, world.colleague)
    upload = InputArtifact(
        company_id=world.company.id,
        uploaded_by_user_id=world.asker.id,
        kind="attachment",
    )
    world.db.add(upload)
    world.db.flush()
    version = InputArtifactVersion(
        artifact_id=upload.id,
        version_number=1,
        original_filename="附件.txt",
        raw_object_key=f"quarantine/{world.company.id}/uncited",
        byte_size=12,
        sha256="b" * 64,
        status="ready",
    )
    world.db.add(version)
    world.db.flush()
    world.db.add(
        AnalysisTaskInputArtifactVersion(
            task_id=earlier.id, artifact_version_id=version.id, position=0
        )
    )
    world.db.flush()
    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_an_older_search_counts_the_whole_scope(world, documents, drawn):
    shared, secret = documents
    fields = {"review": CAUSE, "reads": [world.searched(shared)]}
    narrow = world.save(_answer(shared), scope=[shared], **fields)
    wide = world.save(_answer(shared), scope=[shared, secret], **fields)
    unread = world.save(
        None,
        review=None,
        scope=[shared, secret],
        reads=[world.searched(status="insufficient_evidence")],
    )
    for task in (narrow, wide, unread):
        assert world.readable(task, world.colleague)
        drawn.forget(task)
    assert world.readable(narrow, world.colleague)
    assert not world.readable(wide, world.colleague)
    assert world.readable(wide, world.asker)
    assert world.readable(unread, world.colleague)


def test_an_answer_without_any_recorded_search_counts_the_whole_scope(world, documents):
    shared, secret = documents
    task = world.save(_answer(shared), review=CAUSE, scope=[shared, secret])
    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_a_source_without_even_a_recorded_scope_closes_the_report(world, drawn):
    shared = world.document("shared too", "any", "客户减少采购。")
    earlier = world.save(_answer(shared), review=CAUSE, scope=[])
    task = drawn.data_only(reads=[drawn.exported(earlier)])
    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_an_older_report_lookup_leaves_the_report_to_its_asker(world, drawn):
    task = drawn.data_only(reads=[drawn.exported(drawn.data_only())])
    assert world.readable(task, world.colleague)
    drawn.forget(task)
    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)


def test_the_action_loop_counts_every_title_it_listed(world, documents):
    _shared, secret = documents
    task = world.save(None, review=None, scope=[secret])
    assert world.readable(task, world.colleague)
    usage = task.model_budget_usage
    task.model_budget_usage = {**usage, "calls_by_node": {"action_loop": 1}}
    world.db.flush()
    assert world.readable(task, world.asker)
    assert not world.readable(task, world.colleague)
