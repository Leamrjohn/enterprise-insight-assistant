"""W3-3: a question is refused at the API when nothing downstream could hold it."""

import pytest
from app.core.exceptions import request_validation_handler
from app.db.session import get_db
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.analysis.planner.planning import build_planning_system_prompt
from app.modules.conversations.api import router as conversations_router
from app.modules.conversations.schemas import (
    MAX_QUESTION_CHARS,
    ConversationMessageCreate,
)
from app.modules.organizations.access import require_analysis_permission
from app.modules.runtime.context.engine import build_context
from app.modules.runtime.context.policies.planner import PLANNER
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import ValidationError

# Ordinary business wording, repeated.
SENTENCE = (
    "请分析2025年8月华东区各客户的销售额、回款率和毛利率变化，并结合公司制度说明原因；"
)


def _validation_test_client() -> TestClient:
    test_app = FastAPI()
    test_app.add_exception_handler(
        RequestValidationError,
        request_validation_handler,  # type: ignore[arg-type]
    )
    test_app.include_router(conversations_router)
    test_app.dependency_overrides[require_analysis_permission] = lambda: object()
    test_app.dependency_overrides[get_db] = lambda: None
    return TestClient(test_app)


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


def test_over_limit_message_returns_422_with_actual_length_and_limit() -> None:
    over_count = MAX_QUESTION_CHARS + 5
    raw_content = f"  \u200b{'问' * over_count}\n"

    with _validation_test_client() as test_client:
        response = test_client.post(
            "/conversations/1/messages",
            json={"content": raw_content},
        )

    assert response.status_code == 422
    payload = response.json()
    assert payload["code"] == "validation_error"
    assert f"当前 {over_count} 字" in payload["message"]
    assert f"上限 {MAX_QUESTION_CHARS} 字" in payload["message"]
    assert payload["details"] == [
        {
            "type": "string_too_long",
            "loc": ["body", "content"],
            "msg": payload["message"],
        }
    ]


def test_over_limit_conversation_title_returns_422_with_actual_length_and_limit() -> (
    None
):
    with _validation_test_client() as test_client:
        response = test_client.post(
            "/conversations",
            json={"title": "标" * 256, "data_source_id": 1},
        )

    assert response.status_code == 422
    payload = response.json()
    assert payload["code"] == "validation_error"
    assert "当前 256 字" in payload["message"]
    assert "上限 255 字" in payload["message"]
    assert payload["details"][0]["type"] == "string_too_long"
    assert payload["details"][0]["loc"] == ["body", "title"]
