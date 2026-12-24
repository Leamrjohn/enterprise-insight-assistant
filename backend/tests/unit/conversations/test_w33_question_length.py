"""W3-3: a question is refused at the API when nothing downstream could hold it."""

import pytest
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.analysis.planner.planning import build_planning_system_prompt
from app.modules.conversations.schemas import (
    MAX_QUESTION_CHARS,
    ConversationMessageCreate,
)
from app.modules.runtime.context.engine import build_context
from app.modules.runtime.context.policies.planner import PLANNER
from pydantic import ValidationError

# Ordinary business wording, repeated.
SENTENCE = (
    "请分析2025年8月华东区各客户的销售额、回款率和毛利率变化，并结合公司制度说明原因；"
)


def test_the_limit_counts_what_is_left_after_trimming() -> None:
    longest = "问" * MAX_QUESTION_CHARS
    assert ConversationMessageCreate(content=f"  {longest}\n").content == longest
    with pytest.raises(ValidationError) as caught:
        ConversationMessageCreate(content=longest + "问")
    assert [e["type"] for e in caught.value.errors()] == ["string_too_long"]


def test_the_longest_question_fits_what_reads_it() -> None:
    question = (SENTENCE * 50)[:MAX_QUESTION_CHARS]
    build = build_context(
        PLANNER, {"system": build_planning_system_prompt(), "question": question}
    )
    assert build.fits
    field = PlannerDecision.model_json_schema()["properties"]["resolved_question"]
    assert field["anyOf"][0]["maxLength"] >= MAX_QUESTION_CHARS
