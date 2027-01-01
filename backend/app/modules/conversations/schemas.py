"""Public request and response contracts for conversations."""

from datetime import datetime
from typing import Literal

from app.core.text import strip_invisible_if_str
from pydantic import BaseModel, ConfigDict, Field, field_validator

MessageRole = Literal["user", "assistant"]
MessageStatus = Literal[
    "queued",
    "running",
    # Same set as the conversation_messages status check (x1a2b3c4d5e6).
    "awaiting_review",
    "completed",
    "partial",
    # Decision 42 step 2a-1: ended without delivering a report or answer.
    "incomplete",
    "failed",
    "cancelled",
    # Rows from before waiting_user (decision 42); no longer written.
    "needs_clarification",
    "waiting_user",
]


# The Planner restates the question in at most 1000 (resolved_question), and 2000
# Chinese characters alone already exceed its prompt budget.  Long history on top
# can still make a shorter question fail there.
MAX_QUESTION_CHARS = 1000


class ConversationCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1, max_length=255)
    data_source_id: int | None = Field(default=None, gt=0)

    @field_validator("title", mode="before")
    @classmethod
    def clean_title(cls, value: object) -> object:
        return strip_invisible_if_str(value)


class ConversationMessageCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    content: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    document_ids: list[int] | None = None
    artifact_version_ids: list[int] = Field(default_factory=list, max_length=20)
    # Decision 57: the user's own "deep analysis" switch for this question.
    analysis_depth: Literal["point", "diagnostic"] = "point"

    @field_validator("content", mode="before")
    @classmethod
    def clean_content(cls, value: object) -> object:
        return strip_invisible_if_str(value)

    @field_validator("artifact_version_ids")
    @classmethod
    def validate_artifact_version_ids(cls, value: list[int]) -> list[int]:
        if any(
            isinstance(version_id, bool)
            or not isinstance(version_id, int)
            or version_id <= 0
            for version_id in value
        ):
            raise ValueError("artifact_version_ids must contain positive integers")
        if len(set(value)) != len(value):
            raise ValueError("artifact_version_ids must not contain duplicates")
        return value


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    title: str | None
    company_id: int | None
    data_source_id: int | None
    created_at: datetime
    updated_at: datetime


class ConversationMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    conversation_id: int
    role: MessageRole
    content: str | None
    status: MessageStatus
    analysis_task_id: int | None
    created_at: datetime
    updated_at: datetime


class ExcludedDocument(BaseModel):
    id: int
    name: str


class ConversationMessageAccepted(BaseModel):
    task_id: int
    status: Literal["queued"]
    user_message: ConversationMessageOut
    assistant_message: ConversationMessageOut
    # N-4: selected documents retired since the page loaded, left out of this
    # question; shown by the page, never written into the answer.
    excluded_documents: list[ExcludedDocument] = []


class ConversationTaskRetryAccepted(BaseModel):
    task_id: int
    status: Literal["queued"]
    assistant_message: ConversationMessageOut


FeedbackKind = Literal["useful", "wrong_number", "wrong_citation", "other"]


class ReportFeedbackCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: FeedbackKind
    comment: str = Field(default="", max_length=500)

    @field_validator("comment", mode="before")
    @classmethod
    def clean_comment(cls, value: object) -> object:
        return strip_invisible_if_str(value)


class ReportFeedbackOut(BaseModel):
    write_operation_id: int
    feedback_id: int
    task_id: int
    kind: FeedbackKind
    comment: str
    status: str
    trace_id: str | None = None
