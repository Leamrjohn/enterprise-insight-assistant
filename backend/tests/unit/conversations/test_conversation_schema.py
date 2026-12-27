from datetime import date, datetime, timezone

import pytest
from app.core.exceptions import request_validation_handler
from app.db.session import get_db
from app.modules.conversations.api import router as conversations_router
from app.modules.conversations.schemas import (
    MAX_QUESTION_CHARS,
    ConversationCreate,
    ConversationMessageCreate,
    ConversationMessageOut,
)
from app.modules.knowledge.rag.validity import explicit_periods
from app.modules.organizations.access import require_analysis_permission
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import ValidationError


def test_conversation_title_cannot_be_blank_when_provided() -> None:
    with pytest.raises(ValidationError):
        ConversationCreate(title="   ")


def test_user_message_content_cannot_be_blank() -> None:
    with pytest.raises(ValidationError):
        ConversationMessageCreate(content="   ")


def test_user_message_rejects_duplicate_or_non_positive_artifact_versions() -> None:
    with pytest.raises(ValidationError):
        ConversationMessageCreate(content="分析附件", artifact_version_ids=[7, 7])
    with pytest.raises(ValidationError):
        ConversationMessageCreate(content="分析附件", artifact_version_ids=[0])


def test_queued_assistant_message_allows_null_content() -> None:
    now = datetime.now(timezone.utc)

    message = ConversationMessageOut(
        id=1,
        conversation_id=2,
        role="assistant",
        content=None,
        status="queued",
        analysis_task_id=3,
        created_at=now,
        updated_at=now,
    )

    assert message.content is None


def test_clarification_assistant_message_is_a_valid_terminal_message() -> None:
    now = datetime.now(timezone.utc)

    message = ConversationMessageOut(
        id=1,
        conversation_id=2,
        role="assistant",
        content="请补充时间范围。",
        status="needs_clarification",
        analysis_task_id=3,
        created_at=now,
        updated_at=now,
    )

    assert message.status == "needs_clarification"


@pytest.mark.parametrize("field,value", [("role", "system"), ("status", "retrying")])
def test_message_output_rejects_unknown_role_or_status(field: str, value: str) -> None:
    now = datetime.now(timezone.utc)
    payload = {
        "id": 1,
        "conversation_id": 2,
        "role": "assistant",
        "content": None,
        "status": "queued",
        "analysis_task_id": 3,
        "created_at": now,
        "updated_at": now,
    }
    payload[field] = value

    with pytest.raises(ValidationError):
        ConversationMessageOut.model_validate(payload)


@pytest.mark.parametrize(
    "question",
    [
        "2025年\u200b7月销售额是多少",
        "2025年\u200d7月销售额是多少",
        "2025\u200b年\u200b7\u200b月销售额是多少",
        "\ufeff2025\u200c年\u200d7\u2060月\u202e销售额是多少",
    ],
)
def test_question_strips_invisible_chars_before_period_recognition(
    question: str,
) -> None:
    msg = ConversationMessageCreate(content=question)
    assert msg.content == "2025年7月销售额是多少"
    assert explicit_periods(msg.content, date(2025, 12, 1)) == [
        (date(2025, 7, 1), date(2025, 7, 31))
    ]


def test_question_preserves_line_break_separation_emoji_zwj_and_vs() -> None:
    for sep in ("\x0b", "\x0c", "\x85"):
        msg = ConversationMessageCreate(content=f"销售额 7{sep}8 月")
        assert msg.content == "销售额 7\n8 月"

    emojis = (
        "\U0001f468\u200d\U0001f469\u200d\U0001f467 "
        "\U0001f469\U0001f3fd\u200d\U0001f4bb "
        "\U0001f3f3\ufe0f\u200d\U0001f308 "
        "\U0001f3c3\u200d\u2640\ufe0f "
        "\u2764\ufe0f\u200d\U0001f525 "
        "\U0001f408\u200d\u2b1b "
        "☺\ufe0e ☺\ufe0f 边\U000e0100"
    )
    assert ConversationMessageCreate(content=emojis).content == emojis


def test_question_and_title_strip_nul_and_preserve_newlines_and_fullwidth() -> None:
    conv = ConversationCreate(title="\u200b \x002025年7月\u202e复盘 ")
    assert conv.title == "2025年7月复盘"

    msg = ConversationMessageCreate(
        content="\ufeff2025年\x007月\t销售额，\n第二行\r\n全角１２３（￥100、$200）！\u200b"
    )
    assert msg.content == "2025年7月\t销售额，\n第二行\r\n全角１２３（￥100、$200）！"


def test_invisible_chars_do_not_count_toward_length_limits() -> None:
    longest = "问" * MAX_QUESTION_CHARS
    assert ConversationMessageCreate(content=f"\u200b{longest}\x00").content == longest
    assert ConversationCreate(title="\u200b" + ("标" * 255)).title == "标" * 255


@pytest.mark.parametrize(
    "invisible_only",
    [
        "\u200b",
        "\ufeff\x00\u200d\u2060\u202e",
        "\u3164\u2800\uffa0\u115f\u1160\u034f",
        " \u200b\n\t ",
        " \x0b\x0c\x85 ",
        "\ufe0f",
        "\U000e0100\n",
        "\u200b\ufe0f",
        "\ufe0f\u200d\ufe0f",
    ],
)
def test_only_invisible_chars_rejected_by_schemas_and_returns_422(
    invisible_only: str,
) -> None:
    with pytest.raises(ValidationError):
        ConversationCreate(title=invisible_only)
    with pytest.raises(ValidationError):
        ConversationMessageCreate(content=invisible_only)

    test_app = FastAPI()
    test_app.add_exception_handler(
        RequestValidationError,
        request_validation_handler,  # type: ignore[arg-type]
    )
    test_app.include_router(conversations_router)
    test_app.dependency_overrides[require_analysis_permission] = lambda: object()
    test_app.dependency_overrides[get_db] = lambda: None
    with TestClient(test_app) as test_client:
        response = test_client.post(
            "/conversations/1/messages",
            json={"content": invisible_only},
        )
    assert response.status_code == 422
