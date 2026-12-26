"""#255: a task with attachments resumes from its checkpoint, not from scratch."""

from uuid import uuid4

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.identity.models import User
from app.modules.input_artifacts.attachment_context import TaskAttachmentContext
from app.modules.input_artifacts.models import InputArtifact, InputArtifactVersion
from app.modules.organizations.models import Company
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.models import AnalysisTask, AnalysisTaskInputArtifactVersion

PLAN = {"action": "analyze", "route": "sql"}


@pytest.fixture
def attached():
    """A session and a committed queued task with one attachment.

    Not ``db_session``: its one transaction would keep the company scope set here,
    while each delivery to a Worker starts without one.
    """
    suffix = uuid4().hex
    created = []
    with SessionLocal() as db:

        def add(row):
            db.add(row)
            db.flush()
            created.append(row)
            return row

        try:
            user = add(User(name=f"resume-{suffix}", api_key=f"resume-key-{suffix}"))
            company = add(Company(name=f"resume-{suffix}"))
            set_tenant_scope(db, company.id)
            artifact = add(
                InputArtifact(
                    company_id=company.id,
                    uploaded_by_user_id=user.id,
                    kind="attachment",
                )
            )
            version = add(
                InputArtifactVersion(
                    artifact_id=artifact.id,
                    version_number=1,
                    original_filename="resume.txt",
                    raw_object_key=f"input-artifacts/quarantine/{company.id}/{suffix}",
                    byte_size=12,
                    sha256="a" * 64,
                    status="ready",
                )
            )
            task = add(
                AnalysisTask(
                    user_id=user.id,
                    company_id=company.id,
                    question="分析附件",
                    status="queued",
                    stage="queued",
                )
            )
            db.add(
                AnalysisTaskInputArtifactVersion(
                    task_id=task.id, artifact_version_id=version.id, position=0
                )
            )
            db.commit()
            yield db, task
        finally:
            db.rollback()
            for row in reversed(created):
                db.delete(row)
                db.flush()
            db.commit()


@pytest.mark.parametrize("attachments_changed", [False, True])
def test_a_retry_resumes_only_while_the_attachments_are_the_same(
    attached, monkeypatch, attachments_changed
):
    db, task = attached
    runs = []

    def fake_run_analysis(question, user_id, **kwargs):
        runs.append((kwargs["resume_next_node"], kwargs["resume_state"]))
        if len(runs) == 1:
            kwargs["checkpoint_callback"]("planner_node", "data_node", {"plan": PLAN})
            kwargs["stage_callback"]("querying_data", "data_node")
            raise ConnectionError("redis down")
        return {
            "plan": {"action": "direct_response", "route": None},
            "terminal_result": {"outcome": "direct_response"},
            "final_answer": "续跑完成。",
        }

    monkeypatch.setattr(analysis_tasks, "run_analysis", fake_run_analysis)
    monkeypatch.setattr(
        analysis_tasks, "get_artifact_processing_storage", lambda _settings: object()
    )
    monkeypatch.setattr(
        analysis_tasks,
        "build_task_attachment_context",
        lambda *_args, **_kwargs: TaskAttachmentContext([], {}),
    )

    with pytest.raises(analysis_tasks.RetryableAnalysisTaskError):
        analysis_tasks.process_analysis_task.run(task_id=task.id)
    if attachments_changed:
        db.query(AnalysisTaskInputArtifactVersion).filter_by(task_id=task.id).delete()
        db.commit()
    analysis_tasks.process_analysis_task.run(task_id=task.id)

    rejected = [
        details["reason"]
        for (details,) in db.query(WorkflowEvent.details).filter(
            WorkflowEvent.task_id == task.id,
            WorkflowEvent.event_type == "checkpoint_resume_rejected",
        )
    ]
    assert runs[0] == (None, None)
    next_node, state = runs[1]
    if attachments_changed:
        assert rejected == ["checkpoint_input_contract_changed"]
        assert (next_node, state) == (None, None)
    else:
        assert rejected == []
        assert next_node == "data_node"
        assert state["plan"] == PLAN
