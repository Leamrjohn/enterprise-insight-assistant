"""W1-3: the user's "deep analysis" switch goes from the request to render_mode."""

import pytest
from app.modules.conversations.schemas import ConversationMessageCreate
from app.modules.conversations.state import DEPTH_SNAPSHOT_KEY
from app.modules.workflow.orchestration import nodes
from pydantic import ValidationError
from tests.unit.workflow.test_render_mode import _resolve
from tests.unit.workflow.test_worker_terminal_result import (
    FakeDb,
    FakeTaskRecord,
    _save,
)

WORKFLOW_RESULT = {
    # The static Planner never fills analysis_depth, so the plan says point.
    "plan": {"action": "analyze", "route": "data_only", "analysis_depth": "point"},
    "terminal_result": None,
    "final_answer": "已完成。",
    "review_result": {
        "review_status": "completed",
        "report": {
            "status": "completed",
            "executive_summary": "已完成。",
            "confirmed_facts": [
                {
                    "fact_id": "fact-1",
                    "statement": "销售额为 100。",
                    "data_evidence_ids": ["data-1"],
                }
            ],
            "data_evidence": [
                {
                    "evidence_id": "data-1",
                    "purpose": "销售额",
                    "columns": ["销售额"],
                    "rows": [[100]],
                }
            ],
        },
    },
}


def test_the_request_only_takes_the_two_known_depths() -> None:
    assert ConversationMessageCreate(content="问").analysis_depth == "point"
    with pytest.raises(ValidationError):
        ConversationMessageCreate.model_validate(
            {"content": "问", "analysis_depth": "deepest"}
        )


@pytest.mark.parametrize("preference", ["auto", "answer", "report"])
def test_this_turns_switch_beats_the_saved_preference(preference: str) -> None:
    assert _resolve(
        requested_analysis_depth="diagnostic", default_output_mode=preference
    ) == ("report", "explicit_request")


def test_words_beat_the_switch_and_no_report_means_no_report_view() -> None:
    assert _resolve(
        requested_analysis_depth="diagnostic", requested_output_mode="answer"
    ) == ("answer", "explicit_request")
    assert _resolve(requested_analysis_depth="diagnostic", report=None) == (
        "answer",
        "auto_default_answer",
    )


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        ({DEPTH_SNAPSHOT_KEY: "diagnostic"}, ("report", "explicit_request")),
        ({}, ("answer", "user_preference")),
        (None, ("answer", "user_preference")),
    ],
)
def test_the_worker_reads_the_switch_from_the_task(
    monkeypatch, snapshot, expected
) -> None:
    record = FakeTaskRecord()
    record.context_snapshot = snapshot
    _save(
        FakeDb(),
        record,
        WORKFLOW_RESULT,
        monkeypatch,
        output_settings=("answer", "auto"),
    )

    assert (
        record.result_data["render_mode"],
        record.result_data["render_reason"],
    ) == expected


def test_the_switch_never_reaches_a_prompt() -> None:
    context = {"messages": [], DEPTH_SNAPSHOT_KEY: "diagnostic"}
    assert nodes.planner._planner_conversation_context(
        {"conversation_context": context}  # type: ignore[typeddict-item]
    ) == {"messages": []}
