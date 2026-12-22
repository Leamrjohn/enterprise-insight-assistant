"""W0-2b: what may publish, wait for review, or be kept after validation."""

from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting import reviewer_agent
from app.modules.workflow.lifecycle.publication import decide_completion
from tests.unit.workflow.test_worker_terminal_result import (
    FakeDb,
    FakeTaskRecord,
    _save,
)


@pytest.mark.parametrize("policy", ["auto", "strict", "off"])
def test_a_report_that_failed_validation_is_never_published(policy):
    decision = decide_completion(
        final_answer="x",
        terminal_outcome="completed",
        review_status="completed",
        report=SimpleNamespace(status="completed", hypotheses=[]),
        company_id=1,
        deterministic_validation={"status": "failed", "checks": {}},
        review_policy=policy,
    )
    assert (decision.task_status, decision.report_location) == ("incomplete", "none")
    assert decision.publication == "not_published"


def test_a_partial_report_on_suspected_data_waits_for_review():
    decision = decide_completion(
        final_answer="x",
        terminal_outcome="completed",
        review_status="partial",
        report=SimpleNamespace(status="partial", hypotheses=[]),
        company_id=1,
        render_mode="report",
        suspected_data_present=True,
    )
    assert decision.task_status == "awaiting_review"
    assert decision.reason_code == "suspected_data_formal_report"


def test_the_worker_keeps_no_copy_of_a_report_that_failed_validation(monkeypatch):
    remembered = []
    monkeypatch.setattr(
        analysis_tasks, "persist_report_memory", lambda *a, **k: remembered.append(1)
    )
    record = FakeTaskRecord()
    report = {
        "status": "completed",
        "executive_summary": "销售额为1亿元。",
        "data_evidence": [
            {"evidence_id": "d1", "purpose": "p", "columns": ["s"], "rows": [[1]]}
        ],
        "confirmed_facts": [
            {
                "fact_id": "f1",
                "statement": "销售额为1亿元。",
                "data_evidence_ids": ["d1"],
            }
        ],
    }
    _save(
        FakeDb(),
        record,
        {
            "final_answer": "查询结果未通过数值或格式校验。",
            "review_result": {
                "review_status": "partial",
                "report": report,
                "answer_validation": {"numbers_valid": False},
            },
        },
        monkeypatch,
    )
    assert record.status == "incomplete"
    assert record.result_data["report"] is None
    assert "report" not in record.result_data["review_result"]
    assert "1亿" not in str(record.result_data["review_result"])
    assert remembered == []


@pytest.mark.parametrize("data_valid", [True, False])
def test_a_failure_notice_repeats_the_data_only_when_it_passes(monkeypatch, data_valid):
    monkeypatch.setattr(
        reviewer_agent, "_validate_final_answer", lambda **_: (data_valid, {})
    )
    answer = reviewer_agent._validated_failure_answer(
        "销售额 123456",
        AgentInput(question="q", user_id=1, context={}),
        {"evidence": []},
    )
    assert ("123456" in answer) is data_valid
