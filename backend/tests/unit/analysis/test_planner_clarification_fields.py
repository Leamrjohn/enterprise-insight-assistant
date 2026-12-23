"""W1-3: the Planner reads what the system's last question still lacked."""

import pytest
from app.core.settings import get_settings
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.analysis.planner.planning import (
    PlanningService,
    build_planning_repair_prompt,
    build_planning_user_prompt,
)
from pydantic import ValidationError
from tests.unit.analysis.test_planner_conversation_state import (
    CONTEXT,
    RecordingGateway,
)

NOTE = "conversation_context.clarification_missing_fields 是系统最近一次追问时"
PENDING = {**CONTEXT, "clarification_missing_fields": ["time_range"]}


def test_first_and_repair_prompts_explain_the_missing_fields_only_when_present():
    with pytest.raises(ValidationError) as error:
        PlannerDecision.model_validate({"action": "analyze"})
    for context, shown in ((PENDING, True), (CONTEXT, False), (None, False)):
        for prompt in (
            build_planning_user_prompt("6月", context),
            build_planning_repair_prompt("6月", context, "{}", error.value),
        ):
            assert (NOTE in prompt) is shown
            assert ('"clarification_missing_fields": ["time_range"]' in prompt) is shown


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_every_context_mode_sends_the_missing_fields(monkeypatch, mode):
    monkeypatch.setattr(get_settings(), "context_planner_mode", mode)
    gateway = RecordingGateway()
    PlanningService(gateway=gateway).decide("6月", conversation_context=PENDING)

    prompt = gateway.calls[0]["prompt"]
    assert NOTE in prompt
    assert '"clarification_missing_fields": ["time_range"]' in prompt
