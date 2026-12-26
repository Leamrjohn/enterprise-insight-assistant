"""W4-4 (decision 38): the five-part note of a task that did not finish."""

import ast
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import httpx
import pytest
from app.core.config.snapshot import task_config_scope
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway
from app.core.gateway.fallback import FallbackModelGateway
from app.core.gateway.local import LocalModelGateway
from app.core.gateway.openai import OpenAIGateway
from app.core.settings import get_settings
from app.modules.runtime.model_governance import (
    ExecutionLeaseLost,
    ModelBudgetExceeded,
    record_model_call,
    reserve_model_call,
)
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle import explanation, publication
from app.modules.workflow.lifecycle.explanation import (
    MAX_QUESTION_CHARS,
    MAX_WANTED_CHARS,
    STOPS,
    advice_candidates,
    build_task_unfinished_explanation,
    explain_task,
    explain_unfinished,
    stop_reason,
)
from app.modules.workflow.lifecycle.model_budget import configured_model_budget
from celery.exceptions import SoftTimeLimitExceeded
from openai import APITimeoutError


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


class _LedgerDb:
    """In-memory session double for governed model calls (no database container)."""

    def __init__(self, task, journal: dict | None = None) -> None:
        self.task = task
        self.journal = journal or {}
        self.records: list[ModelCallRecord] = []
        self.commits = 0

    def begin_nested(self):
        return nullcontext()

    def get(self, model, identity, **kwargs):
        if model is ModelCallRecord:
            return self.records[-1] if self.records else None
        return self.task

    def add(self, record) -> None:
        if isinstance(record, ModelCallRecord) and record.id is None:
            record.id = len(self.records) + 1
        self.records.append(record)

    def commit(self) -> None:
        self.commits += 1

    def refresh(self, _value) -> None:
        return None

    def rollback(self) -> None:
        return None

    def flush(self) -> None:
        return None

    def scalar(self, _statement):
        return datetime(2040, 1, 1, tzinfo=UTC)

    def add_all(self, rows) -> None:
        list(rows)


class _GovernedStubGateway(ModelGateway):
    """Test double that reserves and settles budget without network calls."""

    def __init__(
        self,
        answer: str | Exception,
        *,
        provider: str = "deepseek",
        model_name: str = "deepseek-test",
        prompt_tokens: int = 80,
        completion_tokens: int = 25,
    ) -> None:
        self.answer = answer
        self.provider = provider
        self.model_name = model_name
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.calls: list[dict] = []

    def chat(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        json_mode: bool = False,
        timeout_override: int | None = None,
        max_retries: int | None = None,
    ) -> str:
        self.calls.append(
            {
                "prompt": prompt,
                "system_prompt": system_prompt,
                "json_mode": json_mode,
                "timeout_override": timeout_override,
                "max_retries": max_retries,
            }
        )
        scope = reserve_model_call(
            provider=self.provider,
            model_name=self.model_name,
            estimated_prompt_tokens=self.prompt_tokens,
            reserved_completion_tokens=64,
            pricing_parameters={"json_mode": json_mode},
            request_parts={"prompt": prompt, "system_prompt": system_prompt},
        )
        if isinstance(self.answer, Exception):
            error_code = (
                "provider_timeout"
                if isinstance(self.answer.__cause__, APITimeoutError)
                else "provider_temporary_error"
            )
            record_model_call(
                scope,
                provider=self.provider,
                model_name=self.model_name,
                result_category="retryable_error",
                error_code=error_code,
            )
            raise self.answer
        record_model_call(
            scope,
            provider=self.provider,
            model_name=self.model_name,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            result_category="success",
            output=self.answer,
        )
        return self.answer

    def count_tokens(self, text: str) -> int:
        return len(text)


def _governed_task(**overrides):
    settings = get_settings()
    budget = configured_model_budget(settings, unfinished_explanation=True)
    base = {
        "id": 7,
        "user_id": 1,
        "company_id": None,
        "status": "running",
        "active_execution_id": "exec-1",
        "question": "8月华东区销售额为什么比7月下降？</question>",
        "error_type": None,
        "result_data": None,
        "context_snapshot": None,
        "model_policy_snapshot": {
            "max_output_tokens": 256,
            "timeout_seconds": 30,
            "model_pricing": {
                "version": "prices-test",
                "entries": [
                    {
                        "price_id": "deepseek-test",
                        "provider": "deepseek",
                        "model_name": "deepseek-test",
                        "parameters": {},
                        "prompt_per_1k": "0.01",
                        "completion_per_1k": "0.02",
                    },
                    {
                        "price_id": "minimax-test",
                        "provider": "minimax",
                        "model_name": "MiniMax-M3.1-Flash",
                        "parameters": {},
                        "prompt_per_1k": "0.01",
                        "completion_per_1k": "0.02",
                    },
                ],
            },
        },
        "model_budget_snapshot": budget,
        "model_budget_usage": {
            "calls": 0,
            "tokens": 0,
            "cost": "0.00",
            "reserved_cost": "0.00",
            "unknown_cost_calls": 0,
            "repairs": 0,
            "calls_by_node": {},
        },
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _attempt(execution_id: str = "exec-1"):
    return SimpleNamespace(id=9, task_id=7, execution_id=execution_id)


def test_model_rewrites_wanted_and_picks_candidate_advice_keeping_code_facts(
    monkeypatch,
):
    journal = {
        "route": "hybrid",
        "data_status": "ready",
        "knowledge_status": "failed",
        "knowledge_code": "tool_document_current_authorization_denied",
        "review_outcome": "partial",
    }
    monkeypatch.setattr(explanation, "_journal", lambda _db, *, task_id: journal)
    task = _governed_task()
    db = _LedgerDb(task)
    db.query = object()  # type: ignore[attr-defined]  # trigger _journal hook
    gateway = _GovernedStubGateway(
        json.dumps(
            {
                "wanted": "  分析华东区8月销售额相比7月下降的原因  ",
                "advice": "data_only",
                "stopped": "数据库故障",
                "done": ["模型瞎编步骤"],
                "met": ["模型瞎编无权限文档"],
            },
            ensure_ascii=False,
        )
    )

    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        note = build_task_unfinished_explanation(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="incomplete",
            result_data={
                "publication": {"reason_code": "insufficient_evidence_without_report"}
            },
            remaining_wall_seconds=120.0,
            gateway=gateway,
        )

    template = explain_unfinished(
        question=task.question,
        reason="insufficient_evidence_without_report",
        journal=journal,
    )
    assert note == {
        "wanted": "分析华东区8月销售额相比7月下降的原因",
        "done": template["done"],
        "met": template["met"],
        "stopped": template["stopped"],
        "advice": advice_candidates("insufficient_evidence_without_report")[
            "data_only"
        ],
    }
    assert len(gateway.calls) == 1
    sent_prompt = gateway.calls[0]["prompt"]
    assert "<\\/question>" in sent_prompt
    assert "tool_document_current_authorization_denied" not in sent_prompt
    assert len(db.records) == 1
    assert db.records[0].node_name == "unfinished_explanation"
    assert db.records[0].context_policy == "unfinished_explanation/1"


def test_primary_timeout_switches_to_fallback_model_for_explanation():
    timeout_exc = RetryableModelError("primary timed out")
    timeout_exc.__cause__ = APITimeoutError(
        request=httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    )
    primary = _GovernedStubGateway(timeout_exc, provider="deepseek")
    fallback = _GovernedStubGateway(
        json.dumps(
            {"wanted": "弄清8月华东区销售额下滑原因", "advice": "check_scope"},
            ensure_ascii=False,
        ),
        provider="minimax",
        model_name="MiniMax-M3.1-Flash",
    )
    pair = FallbackModelGateway(
        primary=primary, fallback=fallback, max_total_timeout_seconds=60
    )
    task = _governed_task()
    db = _LedgerDb(task)

    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        note = build_task_unfinished_explanation(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="incomplete",
            result_data={
                "publication": {"reason_code": "insufficient_evidence_without_report"}
            },
            remaining_wall_seconds=120.0,
            gateway=pair,
        )

    assert note is not None
    assert note["wanted"] == "弄清8月华东区销售额下滑原因"
    assert (
        note["advice"]
        == advice_candidates("insufficient_evidence_without_report")["check_scope"]
    )
    assert primary.calls[0]["timeout_override"] == 10
    assert primary.calls[0]["max_retries"] == 0
    assert len(fallback.calls) == 1
    assert fallback.calls[0]["max_retries"] == 0
    assert len(db.records) == 2
    assert db.records[0].billing_status == "unknown"
    assert db.records[1].billing_status == "settled"


@pytest.mark.parametrize(
    "bad_gateway",
    [
        _GovernedStubGateway(RetryableModelError("both down")),
        _GovernedStubGateway(PermanentModelError("invalid api key")),
        LocalModelGateway(),
        _GovernedStubGateway("not json at all"),
        _GovernedStubGateway('{"wanted": "分析销售额", "advice": "not_a_candidate"}'),
        _GovernedStubGateway('{"wanted": "   ", "advice": "default"}'),
        _GovernedStubGateway(
            json.dumps(
                {"wanted": "长" * (MAX_WANTED_CHARS + 1), "advice": "default"},
                ensure_ascii=False,
            )
        ),
    ],
)
def test_model_errors_and_invalid_outputs_fall_back_to_template(bad_gateway):
    task = _governed_task()
    db = _LedgerDb(task)

    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        note = build_task_unfinished_explanation(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="incomplete",
            result_data={
                "publication": {"reason_code": "insufficient_evidence_without_report"}
            },
            remaining_wall_seconds=120.0,
            gateway=bad_gateway,
        )

    assert note == explain_unfinished(
        question=task.question,
        reason="insufficient_evidence_without_report",
        journal={},
    )
    if isinstance(bad_gateway, LocalModelGateway):
        assert db.records == []


def test_work_token_exhaustion_still_allows_model_explanation_until_own_or_cost_cap():
    # Work calls (1/1) and work tokens (50/50) are 100% spent.
    exhausted_work_budget = {
        "max_calls": 1,
        "max_calls_per_node": 1,
        "max_repairs": 0,
        "max_total_tokens": 50,
        "max_cost": "0.15",
        "unfinished_explanation_max_calls": 2,
        "unfinished_explanation_max_tokens": 1000,
    }
    task = _governed_task(
        model_budget_snapshot=exhausted_work_budget,
        model_budget_usage={
            "calls": 1,
            "tokens": 50,
            "cost": "0.01",
            "reserved_cost": "0.00",
            "unknown_cost_calls": 0,
            "repairs": 0,
            "calls_by_node": {"planner": 1},
        },
    )
    db = _LedgerDb(task)
    gateway = _GovernedStubGateway(
        json.dumps(
            {"wanted": "分析华东区8月与7月销售额差异", "advice": "split_steps"},
            ensure_ascii=False,
        )
    )

    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        note = build_task_unfinished_explanation(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="incomplete",
            error_type="model_budget_exhausted",
            result_data={
                "answer_result": {
                    "kind": "cannot_answer",
                    "reason_code": "model_budget_exhausted",
                }
            },
            remaining_wall_seconds=120.0,
            gateway=gateway,
        )

    assert note is not None
    assert note["wanted"] == "分析华东区8月与7月销售额差异"
    assert note["advice"] == advice_candidates("model_budget_exhausted")["split_steps"]
    assert task.model_budget_usage["tokens_by_node"] == {"unfinished_explanation": 105}

    # Once explanation's own token cap is too small, it falls back cleanly to template.
    tight_task = _governed_task(
        model_budget_snapshot={
            **exhausted_work_budget,
            "unfinished_explanation_max_tokens": 10,
        }
    )
    tight_db = _LedgerDb(tight_task)
    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        fallback_note = build_task_unfinished_explanation(
            tight_db,  # type: ignore[arg-type]
            task=tight_task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="incomplete",
            error_type="model_budget_exhausted",
            remaining_wall_seconds=120.0,
            gateway=gateway,
        )
    assert fallback_note == explain_unfinished(
        question=tight_task.question,
        reason="model_budget_exhausted",
        journal={},
    )


@pytest.mark.parametrize(
    ("error_type", "result_data", "remaining_seconds"),
    [
        ("TaskDeadlineExceeded", None, 120.0),
        (None, {"publication": {"reason_code": "task_deadline_exceeded"}}, 120.0),
        ("model_budget_exhausted", None, 7.0),
    ],
)
def test_deadline_stop_or_short_remaining_time_skips_model_gateway(
    monkeypatch, error_type, result_data, remaining_seconds
):
    monkeypatch.setattr(
        explanation,
        "get_model_gateway",
        lambda: pytest.fail("must not call model gateway on timeout wrap-up"),
    )
    task = _governed_task()
    db = _LedgerDb(task)

    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        note = build_task_unfinished_explanation(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="failed",
            error_type=error_type,
            result_data=result_data,
            remaining_wall_seconds=remaining_seconds,
        )

    assert note is not None
    assert note["wanted"].startswith("回答你的问题：")


def test_explanation_falls_back_on_soft_time_limit_and_reraises_lease_loss():
    class DeadlineGateway(ModelGateway):
        def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
            raise SoftTimeLimitExceeded()

        def count_tokens(self, text: str) -> int:
            return len(text)

    class LeaseLostGateway(ModelGateway):
        def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
            raise ExecutionLeaseLost("model_call")

        def count_tokens(self, text: str) -> int:
            return len(text)

    task = _governed_task()
    db = _LedgerDb(task)
    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        note = build_task_unfinished_explanation(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="incomplete",
            error_type="model_budget_exhausted",
            remaining_wall_seconds=120.0,
            gateway=DeadlineGateway(),
        )
        assert note == explain_unfinished(
            question=task.question,
            reason="model_budget_exhausted",
            journal={},
        )

        with pytest.raises(ExecutionLeaseLost):
            build_task_unfinished_explanation(
                db,  # type: ignore[arg-type]
                task=task,  # type: ignore[arg-type]
                attempt=_attempt(),  # type: ignore[arg-type]
                status="incomplete",
                error_type="model_budget_exhausted",
                remaining_wall_seconds=120.0,
                gateway=LeaseLostGateway(),
            )


def test_explain_task_reads_saved_explanation_respects_switch_off_and_cancel(
    monkeypatch,
):
    saved = {
        "wanted": "分析华东区8月销售额下滑原因",
        "done": ["理解问题，定下查询计划。"],
        "met": ["公司资料这次没有取到可用的结果。"],
        "stopped": STOPS["insufficient_evidence_without_report"][0],
        "advice": advice_candidates("insufficient_evidence_without_report")[
            "data_only"
        ],
    }
    _switch(monkeypatch, True)
    monkeypatch.setattr(
        explanation, "object_session", lambda _t: pytest.fail("should use saved note")
    )
    assert (
        explain_task(
            _task(status="incomplete", result_data={"unfinished_explanation": saved})
        )
        == saved
    )

    # Turning the switch off hides even a previously saved explanation immediately.
    _switch(monkeypatch, False)
    assert (
        explain_task(
            _task(status="incomplete", result_data={"unfinished_explanation": saved})
        )
        is None
    )

    # A cancelled task never returns an explanation saved before cancellation.
    _switch(monkeypatch, True)
    cancelled_db = SimpleNamespace(begin_nested=nullcontext)
    monkeypatch.setattr(explanation, "object_session", lambda _t: cancelled_db)
    monkeypatch.setattr(explanation, "_journal", lambda _db, *, task_id: {})
    cancelled_note = explain_task(
        _task(status="cancelled", result_data={"unfinished_explanation": saved})
    )
    assert cancelled_note is not None
    assert cancelled_note["stopped"] == "本次分析被取消。"


def test_worker_wrap_up_persists_model_explanation_without_changing_status(monkeypatch):
    task = _governed_task()
    db = _LedgerDb(task)
    gateway = _GovernedStubGateway(
        json.dumps(
            {"wanted": "弄清华东区8月销售额为何下降", "advice": "data_only"},
            ensure_ascii=False,
        )
    )
    monkeypatch.setattr(explanation, "get_model_gateway", lambda: gateway)
    monkeypatch.setattr(analysis_tasks, "checkpoint_stage", lambda *_a, **_k: True)
    monkeypatch.setattr(
        analysis_tasks, "_output_settings", lambda *_a: ("auto", "auto")
    )

    def fake_finish(
        _db,
        *,
        attempt,
        task_status,
        result_summary,
        result_data,
        error_message,
        commit,
        **_kwargs,
    ):
        assert commit is False
        task.status = task_status
        task.result_summary = result_summary
        task.result_data = result_data
        task.error_message = error_message
        return True

    monkeypatch.setattr(analysis_tasks, "finish_execution", fake_finish)
    execution = SimpleNamespace(attempt=_attempt())

    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        analysis_tasks._save_workflow_result(
            db,
            task,  # type: ignore[arg-type]
            execution,  # type: ignore[arg-type]
            {
                "plan": {"action": "analyze", "route": "knowledge_only"},
                "terminal_result": {
                    "outcome": "insufficient_evidence",
                    "reason": "knowledge_insufficient",
                },
                "final_answer": "没有找到足够资料。",
                "data_result": None,
                "knowledge_result": {"status": "insufficient_evidence"},
                "review_result": None,
            },
        )

    assert task.status == "incomplete"
    saved = task.result_data["unfinished_explanation"]
    assert saved["wanted"] == "弄清华东区8月销售额为何下降"
    assert (
        saved["advice"]
        == advice_candidates("insufficient_evidence_without_report")["data_only"]
    )
    assert saved["stopped"] == STOPS["insufficient_evidence_without_report"][0]


def test_openai_gateway_respects_explanation_timeout_and_no_retries(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "30")
    get_settings.cache_clear()
    try:
        gateway = OpenAIGateway(sleeper=lambda _s: None)
        timeouts: list[object] = []

        def fake_create(_client, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            raise APITimeoutError(
                request=httpx.Request(
                    "POST", "https://api.openai.com/v1/chat/completions"
                )
            )

        monkeypatch.setattr("app.core.gateway.openai.create_completion", fake_create)
        task = _governed_task()
        db = _LedgerDb(task)

        with task_config_scope(
            {"version": 1, "values": {"unfinished_explanation_enabled": True}}
        ):
            note = build_task_unfinished_explanation(
                db,  # type: ignore[arg-type]
                task=task,  # type: ignore[arg-type]
                attempt=_attempt(),  # type: ignore[arg-type]
                status="incomplete",
                result_data={
                    "publication": {
                        "reason_code": "insufficient_evidence_without_report"
                    }
                },
                remaining_wall_seconds=9.0,
                gateway=gateway,
            )

        assert timeouts == [4]
        assert note == explain_unfinished(
            question=task.question,
            reason="insufficient_evidence_without_report",
            journal={},
        )
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    ("workflow_error", "expected_status", "reraises"),
    [
        (ModelBudgetExceeded("work budget spent"), "incomplete", False),
        (analysis_tasks.RetryableAnalysisTaskError("upstream_down"), "failed", True),
        (ValueError("unexpected bug"), "failed", True),
    ],
)
@pytest.mark.parametrize("signal_kind", ["deadline", "lease_lost"])
def test_process_analysis_task_wrap_up_handles_soft_time_limit_and_lease_loss(
    monkeypatch, workflow_error, expected_status, reraises, signal_kind
):
    task = _governed_task(
        request_id=None,
        trace_context=None,
        data_source_id=None,
        schema_snapshot_id=None,
        conversation_id=None,
        started_at=None,
        config_snapshot={
            "version": 1,
            "values": {"unfinished_explanation_enabled": True},
        },
    )
    attempt = _attempt()
    attempt.retry_number = 0  # type: ignore[attr-defined]

    class _EmptyQuery:
        def filter(self, *_a, **_k):
            return self

        def all(self):
            return []

        def first(self):
            return None

    class _TaskDb(_LedgerDb):
        def expire_all(self) -> None:
            return None

        def close(self) -> None:
            return None

        def query(self, *_a, **_k):
            return _EmptyQuery()

    db = _TaskDb(task)
    execution = SimpleNamespace(
        task=task,
        attempt=attempt,
        exhausted=None,
        resume_next_node=None,
        resume_state=None,
    )
    lease_losses: list[str] = []
    transitions: list[str] = []

    monkeypatch.setattr(analysis_tasks, "SessionLocal", lambda: db)
    monkeypatch.setattr(analysis_tasks, "_claim_task", lambda *_a, **_k: execution)
    monkeypatch.setattr(
        analysis_tasks,
        "select_planning_memory",
        lambda *_a, **_k: SimpleNamespace(
            planner_memory=[], core_memory=[], manifests={}
        ),
    )
    monkeypatch.setattr(
        analysis_tasks,
        "build_task_attachment_context",
        lambda *_a, **_k: SimpleNamespace(selection_manifest={}, planner_payload=None),
    )
    monkeypatch.setattr(
        analysis_tasks, "planner_memory_reranker", lambda *_a, **_k: None
    )
    monkeypatch.setattr(analysis_tasks, "append_workflow_event", lambda *_a, **_k: None)
    monkeypatch.setattr(
        analysis_tasks, "_record_question_facts", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        analysis_tasks, "finished_workflow_state", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        analysis_tasks,
        "_maintain_execution_lease",
        lambda _e: nullcontext(),
    )
    monkeypatch.setattr(analysis_tasks, "_publish_kept_result", lambda *_a, **_k: False)
    monkeypatch.setattr(analysis_tasks, "keep_extracted_state", lambda *_a, **_k: None)
    monkeypatch.setattr(
        analysis_tasks,
        "_retry_exhausted",
        lambda *_a, **_k: (
            "TaskAttemptsExhausted",
            "已达上限",
            "task_budget_exhausted",
        ),
    )
    monkeypatch.setattr(
        analysis_tasks,
        "_record_lease_lost",
        lambda _db, _att, op: lease_losses.append(op),
    )

    def fake_transition(_db, *, task_status, error_type, error_message, **_kw):
        transitions.append(task_status)
        task.status = task_status
        task.error_type = error_type
        task.error_message = error_message
        return task

    monkeypatch.setattr(analysis_tasks, "transition_execution", fake_transition)
    monkeypatch.setattr(explanation, "_journal", lambda _db, *, task_id: {})
    monkeypatch.setattr(explanation, "execution_wall_seconds", lambda *_a, **_k: 10.0)

    def raise_in_analysis(*_a, **_k):
        raise workflow_error

    monkeypatch.setattr(analysis_tasks, "run_analysis", raise_in_analysis)

    class SignalGateway(ModelGateway):
        def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
            if signal_kind == "deadline":
                raise SoftTimeLimitExceeded()
            raise ExecutionLeaseLost("model_call")

        def count_tokens(self, text: str) -> int:
            return len(text)

    monkeypatch.setattr(explanation, "get_model_gateway", lambda: SignalGateway())

    if signal_kind == "lease_lost":
        # Lease loss never escapes process_analysis_task, even in terminal except blocks.
        analysis_tasks.process_analysis_task.run(task_id=task.id)
        assert transitions == []
        assert lease_losses == ["model_call"]
    else:
        if reraises:
            with pytest.raises(type(workflow_error)):
                analysis_tasks.process_analysis_task.run(task_id=task.id)
        else:
            analysis_tasks.process_analysis_task.run(task_id=task.id)
        assert transitions == [expected_status]
        assert task.status == expected_status
        assert task.result_data["unfinished_explanation"]["wanted"].startswith(
            "回答你的问题："
        )
        assert lease_losses == []


@pytest.mark.parametrize(
    ("question", "wanted", "accepted"),
    [
        ("2025-08华东区销售额为什么下降？", "分析2025年8月华东区销售额下降原因", True),
        ("2025年销售额为什么下降？", "分析2月销售额下降的原因", False),
        ("华东区销售额为什么下降？", "分析华东区销售额下降15%的原因", False),
    ],
)
def test_model_wanted_rejects_unasked_numbers(question, wanted, accepted):
    task = _governed_task(question=question)
    db = _LedgerDb(task)
    gateway = _GovernedStubGateway(
        json.dumps({"wanted": wanted, "advice": "default"}, ensure_ascii=False)
    )
    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        note = build_task_unfinished_explanation(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="incomplete",
            result_data={
                "publication": {"reason_code": "insufficient_evidence_without_report"}
            },
            remaining_wall_seconds=120.0,
            gateway=gateway,
        )

    assert note is not None
    if accepted:
        assert note["wanted"] == wanted
    else:
        assert note["wanted"] == f"回答你的问题：{question}"


@pytest.mark.parametrize(
    ("error_type", "result_data"),
    [
        ("RetryableModelError", None),
        ("RetryableAnalysisTaskError", None),
        ("PermanentModelError", None),
        ("DeliveryExhausted", None),
        (None, {"publication": {"reason_code": "model_service_unavailable"}}),
    ],
)
def test_model_service_outage_wrap_up_skips_model_gateway(
    monkeypatch, error_type, result_data
):
    monkeypatch.setattr(
        explanation,
        "get_model_gateway",
        lambda: pytest.fail("must not call model gateway after model service outage"),
    )
    task = _governed_task()
    db = _LedgerDb(task)
    with task_config_scope(
        {"version": 1, "values": {"unfinished_explanation_enabled": True}}
    ):
        note = build_task_unfinished_explanation(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=_attempt(),  # type: ignore[arg-type]
            status="failed",
            error_type=error_type,
            result_data=result_data,
            remaining_wall_seconds=120.0,
        )
    assert note is not None
    assert note["wanted"].startswith("回答你的问题：")
