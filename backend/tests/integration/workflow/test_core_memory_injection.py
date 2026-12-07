"""P3-3a: the worker hands a user's confirmed core memory blocks to the planner."""

from uuid import uuid4

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.settings import get_settings
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.analysis.action_loop import _build_user_prompt
from app.modules.analysis.planner.planning import build_planning_user_prompt
from app.modules.identity.models import User
from app.modules.memory.models import CoreMemoryBlock
from app.modules.organizations.models import Company, CompanyMember
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.tasks import process_analysis_task

CONSTRAINT = "分析订单时默认排除内部测试账号"


def _run_task(monkeypatch, mode: str, *, role: str = "analyst", block: bool = True):
    """Run one task with a core block in place; return (run kwargs, event details)."""
    monkeypatch.setenv("MEMORY_CORE_BLOCKS_MODE", mode)
    get_settings.cache_clear()
    db = SessionLocal()
    user_id = company_id = task_id = None
    try:
        suffix = uuid4().hex
        user = User(name=f"core-inject-{suffix}", api_key=f"core-inject-{suffix}")
        company = Company(name=f"core-inject-{suffix}")
        db.add_all([user, company])
        db.flush()
        user_id, company_id = user.id, company.id
        db.add(
            CompanyMember(
                company_id=company.id, user_id=user.id, role=role, status="approved"
            )
        )
        set_tenant_scope(db, company.id)
        if block:
            db.add(
                CoreMemoryBlock(
                    company_id=company.id,
                    user_id=user.id,
                    block_key="standing_constraints",
                    content=CONSTRAINT,
                    version=3,
                    updated_by=user.id,
                )
            )
        task = AnalysisTask(
            user_id=user.id,
            company_id=company.id,
            question="上月华东销售额",
            status="queued",
            stage="queued",
        )
        db.add(task)
        db.commit()
        task_id = task.id
        captured: dict = {}

        def fake_run_analysis(question, user_id, **kwargs):
            captured.update(kwargs)
            return {
                "plan": {"action": "direct_response", "route": None},
                "terminal_result": {"outcome": "direct_response"},
                "final_answer": "好的。",
            }

        monkeypatch.setattr(analysis_tasks, "run_analysis", fake_run_analysis)
        process_analysis_task.run(task_id=task.id)
        db.expire_all()
        set_tenant_scope(db, company.id)
        event = (
            db.query(WorkflowEvent)
            .filter(
                WorkflowEvent.task_id == task.id,
                WorkflowEvent.event_type == "context_selected",
            )
            .one()
        )
        return captured, event.details
    finally:
        db.rollback()
        if company_id is not None:
            set_tenant_scope(db, company_id)
        if task_id is not None:
            task = db.get(AnalysisTask, task_id)
            if task is not None:
                db.delete(task)
                db.flush()
        # The company cascades to its members and core blocks.
        if company_id is not None:
            company = db.get(Company, company_id)
            if company is not None:
                db.delete(company)
                db.flush()
        if user_id is not None:
            user = db.get(User, user_id)
            if user is not None:
                db.delete(user)
        db.commit()
        db.close()
        get_settings.cache_clear()


def test_off_changes_nothing(monkeypatch) -> None:
    kwargs, details = _run_task(monkeypatch, "off")
    assert "core_memory" not in kwargs
    assert "core_memory" not in details


def test_shadow_records_blocks_without_injecting(monkeypatch) -> None:
    kwargs, details = _run_task(monkeypatch, "shadow")
    assert "core_memory" not in kwargs
    assert details["core_memory"]["mode"] == "shadow"
    assert details["core_memory"]["blocks"] == [
        {"block_key": "standing_constraints", "version": 3}
    ]


def test_enforce_injects_blocks_and_records_no_text(monkeypatch) -> None:
    kwargs, details = _run_task(monkeypatch, "enforce")
    assert CONSTRAINT in kwargs["core_memory"]
    assert details["core_memory"]["tokens"] > 0
    assert CONSTRAINT not in str(details)


def test_enforce_without_blocks_injects_nothing(monkeypatch) -> None:
    kwargs, details = _run_task(monkeypatch, "enforce", block=False)
    assert "core_memory" not in kwargs
    assert details["core_memory"]["blocks"] == []


def test_enforce_gives_nothing_to_a_role_that_may_not_analyze(monkeypatch) -> None:
    kwargs, details = _run_task(monkeypatch, "enforce", role="viewer")
    assert "core_memory" not in kwargs
    assert details["core_memory"]["blocks"] == []


def test_enforce_skips_archival_memory_when_core_blocks_fill_the_budget(
    monkeypatch,
) -> None:
    monkeypatch.setenv("MEMORY_PLANNER_MAX_TOKENS", "1")
    kwargs, details = _run_task(monkeypatch, "enforce")
    assert CONSTRAINT in kwargs["core_memory"]
    assert kwargs["planner_memory"] == []
    assert details["planner_memory"] == {"skipped": "core_memory_used_budget"}


@pytest.mark.parametrize("core_memory", [None, ""])
def test_prompts_are_unchanged_without_core_memory(core_memory) -> None:
    assert build_planning_user_prompt(
        "问题", None, core_memory=core_memory
    ) == build_planning_user_prompt("问题", None)
    common = {
        "question": "问题",
        "conversation_context": None,
        "history_summary": None,
        "planner_memory": None,
        "document_titles": [],
        "has_documents": False,
        "suspected_data": None,
    }
    assert _build_user_prompt(**common, core_memory=core_memory) == _build_user_prompt(
        **common
    )


def test_prompts_carry_core_memory_when_given() -> None:
    planning = build_planning_user_prompt("问题", None, core_memory=CONSTRAINT)
    assert f"<core_memory>\n{CONSTRAINT}\n</core_memory>" in planning
    assert planning.index("<core_memory>") < planning.index("<planner_memory>")
    loop = _build_user_prompt(
        question="问题",
        conversation_context=None,
        history_summary=None,
        planner_memory=None,
        document_titles=[],
        has_documents=False,
        suspected_data=None,
        core_memory=CONSTRAINT,
    )
    assert f"<core_memory>\n{CONSTRAINT}\n</core_memory>" in loop
