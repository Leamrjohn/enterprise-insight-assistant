"""W2-2: indexing a document again gives its passages new ids.  A report that cited
the old ones stays checkable while the text is the same, and only then."""

import copy

import pytest
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.documents import ingestion
from app.modules.documents.chunk_repository import (
    passage_versions,
    standing_citations,
)
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.ingestion import process_document_chunks
from app.modules.documents.models import Documents
from app.modules.evaluation.observation import (
    _citation_document_paths,
    _citation_security_status,
)
from app.modules.knowledge import tool as rag_module
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.knowledge.schemas import RetrievalBrief
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reporting import citation_validation
from app.modules.reporting.composer import compose_report
from app.modules.reporting.validation import ReportValidationError
from app.modules.reviews.models import ReviewRequest
from app.modules.reviews.service import (
    _validated_draft,
    approve_review_request,
    citable_chunk_ids,
)
from app.modules.workflow import tasks as analysis_tasks
from app.modules.workflow.delivery.outbox import create_analysis_task_event
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from sqlalchemy import func, select
from sqlalchemy.orm import Session

TEXT = (
    "# 差旅标准\n\n## 住宿\n\n住宿费上限为每晚520元。\n\n"
    # Longer than one paragraph chunk: its last piece is packed differently once
    # the stored text replaced the original.
    + "长 " * 700
    + "\n\n## 交通\n\n高铁限二等座。"
)
QUESTION = "住宿费上限是多少？"


class _Embedder:
    def embed(self, _text):
        return [1.0] + [0.0] * 383

    def embed_batch(self, texts):
        return [self.embed(text) for text in texts]


class _Reranker:
    def score(self, _question, passages):
        return [0.9 if "520" in passage else 0.6 for passage in passages]


@pytest.fixture
def indexed(db_session, test_user, monkeypatch):
    """A company with one really indexed document, its report draft and task."""
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _Embedder)
    monkeypatch.setattr(rag_module, "LocalEmbeddingProvider", _Embedder)

    def session():
        return Session(
            bind=db_session.connection(), join_transaction_mode="create_savepoint"
        )

    monkeypatch.setattr(rag_module, "SessionLocal", session)
    monkeypatch.setattr(citation_validation, "SessionLocal", session)
    company = Company(name="w22-company")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=company.id, user_id=test_user.id, role="owner", status="approved"
        )
    )
    set_tenant_scope(db_session, company.id)
    document = _document(db_session, test_user, company, "差旅制度.md")
    document.version_group, document.version_number = "travel", 2
    document.effective_from = func.current_date()
    db_session.commit()
    evidences = _retrieved(company.id, document.id)
    report = compose_report(
        data_result={},
        knowledge_result={
            "status": "ready",
            "answer": "住宿费上限为每晚520元。",
            "evidences": evidences,
        },
        route="knowledge_only",
    ).model_dump(mode="json")
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question=QUESTION,
        status="awaiting_review",
        stage="awaiting_review",
        result_data={"report_draft": report, "answer": "住宿费上限为每晚520元。"},
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(AnalysisTaskDocument(task_id=task.id, document_id=document.id))
    db_session.commit()
    return task, document, evidences


def _document(db, user, company, name):
    document = Documents(
        uploaded_by_user_id=user.id,
        company_id=company.id,
        name=name,
        source="test",
        content=TEXT,
    )
    db.add(document)
    db.commit()
    return process_document_chunks(db, document, get_settings())


def _retrieved(company_id, document_id):
    """What the Knowledge agent hands on, from the real search tool."""
    found = rag_module.RAGTool(reranker=_Reranker()).execute(
        ToolInput(
            parameters={
                "question": QUESTION,
                "company_id": company_id,
                "document_ids": [document_id],
            }
        )
    )
    assert found.success and found.data["status"] == "ready"
    cited = next(e for e in found.data["evidences"] if "520" in e["content"])
    return (
        KnowledgeAgent(support_check=False)
        ._cited_output(
            input=AgentInput(question=QUESTION, user_id=1, context={}),
            gateway=None,
            answer="住宿费上限为每晚520元。",
            cited_chunk_ids=[cited["chunk_id"]],
            evidences=found.data["evidences"],
            validity_window=[],
            brief=RetrievalBrief(question=QUESTION),
            attempts={},
        )
        .evidence
    )


def _chunk_ids(db, document):
    return set(
        db.scalars(
            select(DocumentChunk.id).where(DocumentChunk.document_id == document.id)
        )
    )


def _reindex(db, document):
    before = _chunk_ids(db, document)
    process_document_chunks(db, document, get_settings())
    assert before.isdisjoint(_chunk_ids(db, document))


def _in_flight_ok(task, evidences, *, user_id=None):
    chunk_id = evidences[0]["chunk_id"]
    return citation_validation.validate_citations(
        f"住宿费上限为每晚520元。[引用:{chunk_id}]",
        user_id or task.user_id,
        company_id=task.company_id,
        allowed_chunk_ids={chunk_id},
        evidences=evidences,
    )[0]


def _citable(db, task):
    return citable_chunk_ids(
        db,
        task_id=task.id,
        company_id=task.company_id,
        report=task.result_data["report_draft"],
    )


def _review_request(db, task):
    create_analysis_task_event(db, task_id=task.id).status = "worker_claimed"
    request = ReviewRequest(
        task_id=task.id, company_id=task.company_id, reason_code="review_policy_strict"
    )
    db.add(request)
    db.commit()
    return request


def _approve(db, task, request, reviewer):
    return approve_review_request(
        db,
        request_id=request.id,
        company_id=task.company_id,
        reviewer=reviewer,
        note=None,
    )


def _publish(db, task):
    execution = claim_execution(
        db, task_id=task.id, celery_task_id="w22", worker_id="test"
    )
    analysis_tasks._publish_approved_draft(db, execution.task, execution)


def test_the_report_freezes_where_the_passage_came_from(indexed):
    task, _document, _evidences = indexed
    source = task.result_data["report_draft"]["document_citations"][0]["source"]
    assert source["document_name"] == "差旅制度.md"
    assert source["version_number"] == 2
    assert source["effective_from"] and source["effective_to"] is None
    assert len(source["document_sha256"]) == len(source["content_sha256"]) == 64


def test_the_same_text_indexed_again_keeps_the_citations(db_session, indexed):
    task, document, evidences = indexed
    _reindex(db_session, document)
    assert _in_flight_ok(task, evidences)
    draft = _validated_draft(db_session, task)
    assert draft.document_citations[0].chunk_id == evidences[0]["chunk_id"]
    # The evaluation reads the published report by the same rule.
    assert _citation_security_status(db_session, task=task, report=draft) == "passed"
    assert _citation_document_paths(db_session, task=task, report=draft) == ["test"]


def test_a_waiting_draft_is_approved_and_published_after_indexing_again(
    db_session, test_user, indexed
):
    task, document, _evidences = indexed
    request = _review_request(db_session, task)
    frozen = copy.deepcopy(task.result_data["report_draft"]["document_citations"])
    _reindex(db_session, document)
    assert _approve(db_session, task, request, test_user)
    _reindex(db_session, document)  # and once more between approval and publishing
    _publish(db_session, task)
    db_session.expire_all()
    stored = db_session.get(AnalysisTask, task.id)
    assert stored.status == "completed"
    assert stored.result_data["report"]["document_citations"] == frozen


def _edit_the_passage(document):
    document.content = document.content.replace("520", "620")


def _edit_elsewhere(document):
    document.content += "\n\n上述上限自下月起废止。"


@pytest.mark.parametrize("edit", [_edit_the_passage, _edit_elsewhere])
def test_an_edited_document_no_longer_backs_the_citation(db_session, indexed, edit):
    task, document, evidences = indexed
    edit(document)
    db_session.commit()
    _reindex(db_session, document)
    assert not _in_flight_ok(task, evidences)
    with pytest.raises(ValueError, match="changed while the draft waited"):
        _validated_draft(db_session, task)


# Issue #277: an edit changes the document at once, its chunks only when it is
# indexed again; until then the cited chunk id is still in the database.


def _save_unindexed(db, document, edit):
    before = _chunk_ids(db, document)
    edit(document)
    document.status = "pending"
    db.commit()
    assert _chunk_ids(db, document) == before


@pytest.mark.parametrize("edit", [_edit_the_passage, _edit_elsewhere])
def test_an_edit_not_indexed_yet_blocks_approval(db_session, test_user, indexed, edit):
    task, document, evidences = indexed
    request = _review_request(db_session, task)
    _save_unindexed(db_session, document, edit)
    assert not _in_flight_ok(task, evidences)
    with pytest.raises(ValueError, match="changed while the draft waited"):
        _approve(db_session, task, request, test_user)
    db_session.expire_all()
    assert (request.status, task.status) == ("pending", "awaiting_review")


def test_an_edit_not_indexed_yet_blocks_publishing_after_approval(
    db_session, test_user, indexed
):
    task, document, _evidences = indexed
    request = _review_request(db_session, task)
    assert _approve(db_session, task, request, test_user)
    _save_unindexed(db_session, document, _edit_the_passage)
    with pytest.raises(ReportValidationError):
        _publish(db_session, task)


def test_a_rename_not_indexed_yet_keeps_the_citations(db_session, test_user, indexed):
    task, document, evidences = indexed
    request = _review_request(db_session, task)
    _save_unindexed(
        db_session, document, lambda row: setattr(row, "name", "差旅制度（新）.md")
    )
    assert _in_flight_ok(task, evidences)
    assert _approve(db_session, task, request, test_user)


def _refreeze(db, task, evidences, source):
    """The same draft and evidence with another recorded source."""
    data = copy.deepcopy(task.result_data)
    data["report_draft"]["document_citations"][0]["source"] = source
    task.result_data = data
    db.commit()
    return [{**evidences[0], "source": source}]


def test_a_citation_from_before_the_hashes_is_still_checked_by_id(db_session, indexed):
    task, document, evidences = indexed
    evidences = _refreeze(db_session, task, evidences, None)
    _save_unindexed(db_session, document, _edit_the_passage)
    assert _in_flight_ok(task, evidences)
    assert _validated_draft(db_session, task)


def test_a_passage_edited_while_it_was_searched_is_not_citable(db_session, indexed):
    # passage_versions gives a document that is not "completed" no hashes.
    task, document, evidences = indexed
    source = {**evidences[0]["source"], "document_sha256": None, "content_sha256": None}
    evidences = _refreeze(db_session, task, evidences, source)
    _save_unindexed(db_session, document, _edit_the_passage)
    assert not _in_flight_ok(task, evidences)
    assert evidences[0]["chunk_id"] not in _citable(db_session, task)


def test_a_document_without_stored_text_is_citable_until_it_gets_one(
    db_session, indexed
):
    task, document, evidences = indexed
    text = document.content
    document.content = None
    db_session.commit()
    chunk_id = evidences[0]["chunk_id"]
    hashes = passage_versions(
        db_session, company_id=task.company_id, chunk_ids=[chunk_id]
    )[chunk_id]
    assert hashes["document_sha256"] is None and hashes["content_sha256"]
    evidences = _refreeze(
        db_session, task, evidences, {**evidences[0]["source"], **hashes}
    )
    assert _in_flight_ok(task, evidences)
    assert chunk_id in _citable(db_session, task)
    # Nothing proves the text once the row itself is gone.
    gone = [{**evidences[0], "chunk_id": -1}]
    assert not standing_citations(
        db_session, company_id=task.company_id, citations=gone
    )
    _save_unindexed(db_session, document, lambda row: setattr(row, "content", text))
    assert not _in_flight_ok(task, evidences)
    assert chunk_id not in _citable(db_session, task)


def test_an_edited_document_not_indexed_yet_gives_no_hashes(db_session, indexed):
    # New text beside old passages: hashing both would vouch for the edit.
    task, document, evidences = indexed
    chunk_ids = [evidences[0]["chunk_id"]]
    assert passage_versions(db_session, company_id=task.company_id, chunk_ids=chunk_ids)
    _edit_elsewhere(document)
    document.status = "pending"
    db_session.commit()
    assert not passage_versions(
        db_session, company_id=task.company_id, chunk_ids=chunk_ids
    )


def test_a_retired_document_no_longer_backs_the_citation(db_session, indexed):
    task, document, evidences = indexed
    _reindex(db_session, document)
    document.retired_at = func.now()
    db_session.commit()
    assert not _in_flight_ok(task, evidences)
    assert evidences[0]["chunk_id"] not in _citable(db_session, task)


def test_a_role_that_may_not_read_the_document_still_fails(db_session, indexed):
    task, document, evidences = indexed
    _reindex(db_session, document)
    assert _in_flight_ok(task, evidences)
    db_session.query(CompanyMember).filter_by(user_id=task.user_id).update(
        {"role": "analyst"}
    )
    document.min_view_role = "admin"
    db_session.commit()
    assert not _in_flight_ok(task, evidences)


def test_a_document_outside_the_task_scope_is_not_citable(db_session, indexed):
    task, document, _evidences = indexed
    _reindex(db_session, document)
    db_session.query(AnalysisTaskDocument).filter_by(task_id=task.id).delete()
    db_session.commit()
    assert _citable(db_session, task) == set()


def test_another_companys_document_never_stands(db_session, test_user, indexed):
    task, _document_row, _evidences = indexed
    other = Company(name="w22-other")
    db_session.add(other)
    db_session.flush()
    set_tenant_scope(db_session, other.id)
    theirs = _document(db_session, test_user, other, "别家.md")
    evidences = _retrieved(other.id, theirs.id)
    _reindex(db_session, theirs)
    # Asked under their scope, so the company filter, not row security, refuses.
    assert standing_citations(db_session, company_id=other.id, citations=evidences)
    assert not standing_citations(
        db_session, company_id=task.company_id, citations=evidences
    )
    assert not standing_citations(db_session, company_id=None, citations=evidences)


def test_a_draft_without_hashes_is_refused_as_before(db_session, indexed):
    task, document, evidences = indexed
    draft = copy.deepcopy(task.result_data)
    draft["report_draft"]["document_citations"][0].pop("source")
    task.result_data = draft
    db_session.commit()
    _reindex(db_session, document)
    with pytest.raises(ValueError, match="changed while the draft waited"):
        _validated_draft(db_session, task)
    assert not _in_flight_ok(
        task, [{k: v for k, v in evidences[0].items() if k != "source"}]
    )
