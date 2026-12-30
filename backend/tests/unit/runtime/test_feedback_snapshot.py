"""Unit tests for feedback metadata extraction, redaction, and savepoint isolation."""

from unittest.mock import MagicMock

import pytest
from app.core.redaction import REDACTED
from app.modules.runtime.writes.feedback_snapshot import (
    extract_trace_id,
    sanitize_snapshot_value,
    write_feedback_snapshot,
)
from app.modules.runtime.writes.platform_models import ReportFeedback
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.models import AnalysisTask
from app.tool_service.writes import build_feedback_snapshot_payload
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.exc import SQLAlchemyError


def test_extract_trace_id_validates_w3c_traceparent() -> None:
    valid = "00-0123456789ABCDEF0123456789abcdef-0123456789abcdef-01"
    assert extract_trace_id(valid) == "0123456789abcdef0123456789abcdef"
    assert extract_trace_id(None) is None
    assert extract_trace_id("") is None
    assert extract_trace_id("00-" + ("0" * 32) + "-0123456789abcdef-01") is None
    assert extract_trace_id("00-not-a-trace-id-01") is None


def test_sanitize_snapshot_preserves_token_and_key_metrics_while_masking_secrets() -> (
    None
):
    raw = {
        "password": 123456,
        "api_key": 999888,
        "secret_key": "my-top-secret",
        "access_token": "tok-abc",
        "authorization": "Bearer xyz",
        "Set-Cookie": "session=secret-cookie",
        "x-api-key": "header-secret-key",
        "token": "standalone-token-value",
        "prompt_tokens": 1200,
        "completion_tokens": 340,
        "reserved_prompt_tokens": 1500,
        "prompt_cache_hit_tokens": 640,
        "prompt_cache_miss_tokens": 560,
        "pricing_key": "deepseek:deepseek-chat",
        "idempotency_key": "idem-123",
        "question": "联系 13800000000 并用 sk-test1234567890",
    }

    cleaned = sanitize_snapshot_value(raw)

    assert cleaned["password"] == REDACTED
    assert cleaned["api_key"] == REDACTED
    assert cleaned["secret_key"] == REDACTED
    assert cleaned["access_token"] == REDACTED
    assert cleaned["authorization"] == REDACTED
    assert cleaned["Set-Cookie"] == REDACTED
    assert cleaned["x-api-key"] == REDACTED
    assert cleaned["token"] == REDACTED
    assert cleaned["prompt_tokens"] == 1200
    assert cleaned["completion_tokens"] == 340
    assert cleaned["reserved_prompt_tokens"] == 1500
    assert cleaned["prompt_cache_hit_tokens"] == 640
    assert cleaned["prompt_cache_miss_tokens"] == 560
    assert cleaned["pricing_key"] == "deepseek:deepseek-chat"
    assert cleaned["idempotency_key"] == "idem-123"
    assert "13800000000" not in cleaned["question"]
    assert "sk-test1234567890" not in cleaned["question"]


def test_build_feedback_snapshot_payload_drops_business_rows_and_doc_bodies() -> None:
    task = AnalysisTask(
        user_id=1,
        question="销售额下降原因？",
        status="completed",
        stage="completed",
        trace_context="00-abcdef0123456789abcdef0123456789-0123456789abcdef-01",
        config_snapshot_hash="cfg-hash-1",
        result_data={
            "render_mode": "report",
            "report": {
                "executive_summary": "汇总",
                "confirmed_facts": [{"statement": "事实1"}],
                "data_evidence": [
                    {
                        "evidence_id": "ev-1",
                        "purpose": "月度销售",
                        "columns": ["region", "amount"],
                        "rows": [["华东", 999999]],
                    }
                ],
                "document_citations": [
                    {
                        "chunk_id": 12,
                        "document_id": 3,
                        "score": 0.91,
                        "excerpt": "不应进入快照的正文片段",
                        "source": {"document_name": "制度.md", "version_number": 1},
                    }
                ],
            },
        },
    )
    feedback = ReportFeedback(
        id=42,
        company_id=1,
        user_id=1,
        task_id=99,
        kind="wrong_number",
        comment="数字偏高",
        trace_id="abcdef0123456789abcdef0123456789",
        prompt_set_version="prompts@1234567890abcdef",
        config_snapshot_hash="cfg-hash-1",
    )

    fake_db = MagicMock()
    fake_query = MagicMock()
    fake_query.filter.return_value = fake_query
    fake_query.order_by.return_value = fake_query
    fake_query.limit.return_value = fake_query
    fake_query.all.side_effect = [
        [(7,)],  # AnalysisTaskDocument
        [],  # AnalysisTaskInputArtifactVersion
        [
            ToolCallRecord(task_id=99, tool_name="second_call", status="ok"),
            ToolCallRecord(task_id=99, tool_name="first_call", status="ok"),
        ],  # ToolCallRecord (DESC from DB, reversed back to chronological)
        [
            WorkflowEvent(
                task_id=99,
                sequence=2,
                event_type="node_end",
                node_name="reviewer",
            ),
            WorkflowEvent(
                task_id=99,
                sequence=1,
                event_type="node_start",
                node_name="planner",
            ),
        ],  # WorkflowEvent (DESC from DB, reversed back to chronological)
        [
            ModelCallRecord(
                task_id=99,
                node_name="planner",
                provider="deepseek",
                model_name="deepseek-chat",
                prompt_version="prompts@1234567890abcdef",
                pricing_key="deepseek:deepseek-chat",
                billing_status="settled",
                prompt_tokens=800,
                completion_tokens=150,
                reserved_prompt_tokens=900,
                reserved_completion_tokens=200,
                cost="0.002000",
                duration_ms=320,
                result_category="success",
                resource_usage={
                    "served_model": "deepseek-chat",
                    "prompt_cache_hit_tokens": 512,
                    "prompt_cache_miss_tokens": 288,
                    "api_key": 77777,
                },
            )
        ],
    ]
    fake_db.query.return_value = fake_query

    payload = sanitize_snapshot_value(
        build_feedback_snapshot_payload(fake_db, task=task, feedback=feedback)
    )

    assert [c["tool_name"] for c in payload["tool_calls"]] == [
        "first_call",
        "second_call",
    ]
    assert [e["sequence"] for e in payload["workflow_events"]] == [1, 2]
    desc_order_exprs = [
        str(call.args[0]) for call in fake_query.order_by.call_args_list
    ]
    assert any("tool_call_records.id DESC" in expr for expr in desc_order_exprs)
    assert any("workflow_events.id DESC" in expr for expr in desc_order_exprs)
    assert any("model_call_records.id DESC" in expr for expr in desc_order_exprs)

    assert payload["report_meta"]["data_evidence"] == [
        {
            "evidence_id": "ev-1",
            "purpose": "月度销售",
            "columns": ["region", "amount"],
            "row_count": 1,
        }
    ]
    assert payload["report_meta"]["document_citations"] == [
        {
            "chunk_id": 12,
            "document_id": 3,
            "score": 0.91,
            "source": {"document_name": "制度.md", "version_number": 1},
        }
    ]
    assert "不应进入快照的正文片段" not in str(payload)
    assert "999999" not in str(payload)
    mc = payload["model_calls"][0]
    assert mc["prompt_tokens"] == 800
    assert mc["completion_tokens"] == 150
    assert mc["pricing_key"] == "deepseek:deepseek-chat"
    assert mc["resource_usage"]["prompt_cache_hit_tokens"] == 512
    assert mc["resource_usage"]["api_key"] == REDACTED


def test_write_feedback_snapshot_rolls_back_savepoint_and_reraises_soft_timeout() -> (
    None
):
    savepoint = MagicMock()
    db = MagicMock()
    db.begin_nested.return_value = savepoint
    db.execute.side_effect = SQLAlchemyError("simulated snapshot insert error")

    ok = write_feedback_snapshot(
        db,
        feedback_id=1,
        company_id=1,
        user_id=1,
        conversation_id=1,
        task_id=1,
        trace_id=None,
        build_payload=lambda: {"ok": True},
    )

    assert ok is False
    savepoint.rollback.assert_called_once()
    savepoint.commit.assert_not_called()

    savepoint.reset_mock()
    db.execute.side_effect = None

    def _fail_build() -> dict[str, object]:
        raise SQLAlchemyError("simulated build error")

    ok_build = write_feedback_snapshot(
        db,
        feedback_id=1,
        company_id=1,
        user_id=1,
        conversation_id=1,
        task_id=1,
        trace_id=None,
        build_payload=_fail_build,
    )
    assert ok_build is False
    savepoint.rollback.assert_called_once()
    savepoint.commit.assert_not_called()

    def _timeout_build() -> dict[str, object]:
        raise SoftTimeLimitExceeded()

    with pytest.raises(SoftTimeLimitExceeded):
        write_feedback_snapshot(
            db,
            feedback_id=1,
            company_id=1,
            user_id=1,
            conversation_id=1,
            task_id=1,
            trace_id=None,
            build_payload=_timeout_build,
        )

    db.execute.side_effect = SoftTimeLimitExceeded()
    with pytest.raises(SoftTimeLimitExceeded):
        write_feedback_snapshot(
            db,
            feedback_id=1,
            company_id=1,
            user_id=1,
            conversation_id=1,
            task_id=1,
            trace_id=None,
            build_payload=lambda: {"ok": True},
        )
