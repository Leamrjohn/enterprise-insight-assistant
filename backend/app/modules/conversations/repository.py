"""Database operations for conversations and their display messages."""

from app.modules.conversations.models import (
    WAITING_FOR_USER,
    Conversation,
    ConversationMessage,
    ConversationMessageIdempotencyRecord,
)
from sqlalchemy import func
from sqlalchemy.orm import Query, Session


def create_conversation(
    db: Session,
    *,
    user_id: int,
    title: str | None,
    company_id: int | None = None,
    data_source_id: int | None = None,
) -> Conversation:
    conversation = Conversation(
        user_id=user_id,
        title=title,
        company_id=company_id,
        data_source_id=data_source_id,
    )
    db.add(conversation)
    db.flush()
    return conversation


def get_conversation_by_id(
    db: Session,
    *,
    conversation_id: int,
    user_id: int,
    company_id: int | None = None,
) -> Conversation | None:
    return (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
            Conversation.company_id == company_id,
        )
        .first()
    )


def get_conversations(
    db: Session, *, user_id: int, company_id: int | None = None
) -> list[Conversation]:
    return (
        db.query(Conversation)
        .filter(Conversation.user_id == user_id, Conversation.company_id == company_id)
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        .all()
    )


def create_message(
    db: Session,
    *,
    conversation_id: int,
    role: str,
    content: str | None,
    status: str,
    analysis_task_id: int | None = None,
) -> ConversationMessage:
    message = ConversationMessage(
        conversation_id=conversation_id,
        role=role,
        content=content,
        status=status,
        analysis_task_id=analysis_task_id,
    )
    db.add(message)
    db.flush()
    return message


def get_messages(
    db: Session,
    *,
    conversation_id: int,
) -> list[ConversationMessage]:
    return (
        db.query(ConversationMessage)
        .filter(ConversationMessage.conversation_id == conversation_id)
        .order_by(ConversationMessage.created_at.asc(), ConversationMessage.id.asc())
        .all()
    )


def get_assistant_message_by_task_id(
    db: Session,
    *,
    task_id: int,
) -> ConversationMessage | None:
    return (
        db.query(ConversationMessage)
        .filter(
            ConversationMessage.analysis_task_id == task_id,
            ConversationMessage.role == "assistant",
        )
        .first()
    )


def touch_conversation(db: Session, *, conversation_id: int) -> None:
    db.query(Conversation).filter(Conversation.id == conversation_id).update(
        {Conversation.updated_at: func.now()},
        synchronize_session=False,
    )


def get_first_user_message(
    db: Session,
    *,
    conversation_id: int,
    before_message_id: int,
) -> ConversationMessage | None:
    """Earliest non-empty user message before ``before_message_id`` (never assistant)."""
    return (
        db.query(ConversationMessage)
        .filter(
            ConversationMessage.conversation_id == conversation_id,
            ConversationMessage.id < before_message_id,
            ConversationMessage.role == "user",
            ConversationMessage.content.is_not(None),
            func.btrim(ConversationMessage.content, " \t\n\r") != "",
        )
        .order_by(ConversationMessage.id.asc())
        .limit(1)
        .first()
    )


def get_older_user_messages(
    db: Session,
    *,
    conversation_id: int,
    before_message_id: int,
    limit: int = 50,
) -> list[ConversationMessage]:
    messages = (
        db.query(ConversationMessage)
        .filter(
            ConversationMessage.conversation_id == conversation_id,
            ConversationMessage.id < before_message_id,
            ConversationMessage.role == "user",
            ConversationMessage.content.is_not(None),
        )
        .order_by(ConversationMessage.id.desc())
        .limit(limit)
        .all()
    )
    return list(reversed(messages))


def history_messages(
    db: Session, *, conversation_id: int
) -> Query[ConversationMessage]:
    """The messages that count as history, for the Planner and the summary alike.

    Failure, cancellation and review notices say nothing about the business.
    """
    return db.query(ConversationMessage).filter(
        ConversationMessage.conversation_id == conversation_id,
        ConversationMessage.content.is_not(None),
        # N-15: the system's own question is history the user is answering.
        ConversationMessage.status.in_(("completed", "partial", *WAITING_FOR_USER)),
    )


def get_recent_context_messages(
    db: Session,
    *,
    conversation_id: int,
    before_message_id: int,
    limit: int,
) -> list[ConversationMessage]:
    messages = (
        history_messages(db, conversation_id=conversation_id)
        .filter(ConversationMessage.id < before_message_id)
        .order_by(ConversationMessage.created_at.desc(), ConversationMessage.id.desc())
        .limit(limit)
        .all()
    )
    return list(reversed(messages))


def get_message_idempotency_record(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    idempotency_key: str,
) -> ConversationMessageIdempotencyRecord | None:
    return (
        db.query(ConversationMessageIdempotencyRecord)
        .filter(
            ConversationMessageIdempotencyRecord.company_id == company_id,
            ConversationMessageIdempotencyRecord.user_id == user_id,
            ConversationMessageIdempotencyRecord.idempotency_key == idempotency_key,
        )
        .one_or_none()
    )


def get_message_by_id(
    db: Session,
    *,
    message_id: int,
    conversation_id: int,
) -> ConversationMessage | None:
    return (
        db.query(ConversationMessage)
        .filter(
            ConversationMessage.id == message_id,
            ConversationMessage.conversation_id == conversation_id,
        )
        .one_or_none()
    )
