"""W4-4 (decision 38): the five-part note of a task that did not finish."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.modules.workflow.lifecycle import explanation, publication
from app.modules.workflow.lifecycle.explanation import (
    MAX_QUESTION_CHARS,
    STOPS,
    explain_task,
    explain_unfinished,
    stop_reason,
)


def _explain(reason="insufficient_evidence_without_report", **journal):
    return explain_unfinished(
        question="8月销售额为什么下降？", reason=reason, journal=journal
    )


def test_says_the_five_parts():
    assert _explain(
        route="hybrid",
        data_status="ready",
        knowledge_status="failed",
        knowledge_code="knowledge_retrieval_failed",
        review_outcome="partial",
    ) == {
        "wanted": "回答你的问题：8月销售额为什么下降？",
        "done": [
            "理解问题，定下查询计划。",
            "尝试查询经营数据。",
            "尝试检索公司资料。",
            "核对查到的内容。",
        ],
        "met": [
            "经营数据查到了内容，但没有形成可以发布的结论。",
            "公司资料这次没有取到可用的结果。",
        ],
        "stopped": "查到的依据不足以支持结论，系统不猜测答案，所以停止。",
        "advice": "补充相关数据或资料，或换一种问法后重新提问。",
    }


def test_a_denied_source_reads_like_a_failed_one():
    denied = _explain(
        route="knowledge_only",
        knowledge_status="failed",
        knowledge_code="tool_document_current_authorization_denied",
    )
    failed = _explain(
        route="knowledge_only",
        knowledge_status="failed",
        knowledge_code="knowledge_retrieval_failed",
    )
    assert denied == failed


@pytest.mark.parametrize(
    ("status", "code", "met"),
    [
        (
            "insufficient_evidence",
            "no_matching_records",
            "经营数据没有提供足够回答这个问题的依据。",
        ),
        (
            "failed",
            "query_contract_incomplete",
            "经营数据没有提供足够回答这个问题的依据。",
        ),
        # Found, though its check did not finish.
        (
            "ready",
            "knowledge_support_unverified",
            "经营数据查到了内容，但没有形成可以发布的结论。",
        ),
        ("failed", "sql_statement_timeout", "查询经营数据超时。"),
        ("failed", "a_code_nobody_registered", "经营数据这次没有取到可用的结果。"),
        (None, None, "查询经营数据这一步没有完成。"),
        ("not_run", None, "查询经营数据这一步没有完成。"),
    ],
)
def test_what_a_source_met(status, code, met):
    note = _explain(route="data_only", data_status=status, data_code=code)
    assert note["met"] == [met]


def test_a_new_plan_does_not_hide_what_was_already_read():
    # A replan clears the plan and both results; only the history is left.
    note = _explain(
        reason="model_budget_exhausted",
        loop_history=[
            {"action": "replan", "reason": "x", "data_status": "ready"},
        ],
    )
    assert note["done"] == ["理解问题，定下查询计划。", "尝试查询经营数据。"]
    assert note["met"] == ["经营数据查到了内容，但没有形成可以发布的结论。"]


@pytest.mark.parametrize(
    ("reason", "journal"),
    [
        ("human_review_rejected", {"review_outcome": "passed"}),
        ("deterministic_validation_failed", {"review_outcome": "validation_failed"}),
        # Refused in an earlier round; the task then ran out of time.
        (
            "TaskDeadlineExceeded",
            {
                "loop_history": [
                    {"reason": "validation_failure", "data_status": "ready"}
                ]
            },
        ),
    ],
)
def test_a_refused_result_is_not_described(reason, journal):
    note = _explain(reason=reason, route="data_only", data_status="ready", **journal)
    assert len(note["met"]) == 1
    assert "不展示" in note["met"][0]


def test_a_task_that_never_started():
    note = _explain(reason="DeliveryExhausted")
    assert note["done"] == ["没有留下已完成步骤的记录。"]
    assert note["met"] == ["没有留下可以说明的查询结果。"]


@pytest.mark.parametrize(
    ("journal", "reason"),
    [
        ({"planning_too_long": True, "planning_failed": True}, "planning_too_long"),
        ({"planning_failed": True}, "planning_failed"),
        # The first plan was carried out; a later one failed.
        (
            {"planning_failed": True, "loop_history": [{"data_status": "ready"}]},
            "workflow_failed",
        ),
        # An old failure followed by a plan that worked.
        ({"planning_failed": True, "route": "data_only"}, "workflow_failed"),
    ],
)
def test_a_failed_plan_is_not_blamed_on_missing_evidence(journal, reason):
    note = _explain(reason="workflow_failed", **journal)
    assert (note["stopped"], note["advice"]) == STOPS[reason]


def test_a_long_question_is_cut():
    note = explain_unfinished(question="问" * 5000, reason=None, journal={})
    assert note["wanted"] == f"回答你的问题：{'问' * MAX_QUESTION_CHARS}…"


def _unfinished_reason_codes() -> set[str]:
    """Every literal reason decide_completion ends an unfinished task with."""
    tree = ast.parse(Path(publication.__file__).read_text(encoding="utf-8"))
    codes = set()
    for call in ast.walk(tree):
        if (
            isinstance(call, ast.Call)
            and getattr(call.func, "id", None) == "CompletionDecision"
            and len(call.args) == 5
            and getattr(call.args[0], "value", None) in explanation.UNFINISHED_STATUSES
            and isinstance(call.args[4], ast.Constant)
        ):
            codes.add(call.args[4].value)
    return codes


def test_every_reason_a_task_stops_for_is_registered():
    codes = _unfinished_reason_codes()
    assert "workflow_failed" in codes  # the scan found something
    codes |= publication.STOPPED_EARLY_REASONS | {publication.EMPTY_REPORT_REASON}
    assert codes <= STOPS.keys()


def _task(**fields):
    return SimpleNamespace(
        **{
            "id": 1,
            "status": "failed",
            "question": "问题",
            "error_type": None,
            "result_data": None,
            **fields,
        }
    )


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        # Cancelled while waiting for a retry: the old error is not why it ended.
        ({"status": "cancelled", "error_type": "RetryableModelError"}, "cancelled"),
        ({"error_type": "TaskDeadlineExceeded"}, "TaskDeadlineExceeded"),
        (
            {"result_data": {"publication": {"reason_code": "workflow_failed"}}},
            "workflow_failed",
        ),
        (
            {"result_data": {"answer_result": {"reason_code": "repeated_failure"}}},
            "repeated_failure",
        ),
        ({"error_type": "ZeroDivisionError"}, None),
    ],
)
def test_stop_reason(fields, reason):
    assert stop_reason(_task(**fields)) == reason


def _switch(monkeypatch, on):
    monkeypatch.setattr(
        explanation,
        "get_settings",
        lambda: SimpleNamespace(unfinished_explanation_enabled=on),
    )


@pytest.mark.parametrize(
    ("on", "status"),
    [(False, "failed"), (True, "completed"), (True, "running"), (True, "waiting_user")],
)
def test_nothing_when_off_or_not_unfinished(monkeypatch, on, status):
    _switch(monkeypatch, on)
    monkeypatch.setattr(
        explanation, "object_session", lambda task: pytest.fail("read the journal")
    )
    assert explain_task(_task(status=status)) is None


def test_a_failure_does_not_cost_the_task_view(monkeypatch):
    _switch(monkeypatch, True)

    class Broken:
        def begin_nested(self):
            raise RuntimeError("database")

    monkeypatch.setattr(explanation, "object_session", lambda task: Broken())
    assert explain_task(_task()) is None
