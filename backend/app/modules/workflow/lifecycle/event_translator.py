"""Deterministic whitelist translator from WorkflowEvent rows to safe Chinese SSE messages.

Zero LLM calls, zero dynamic string interpolation from event payloads:
only fixed allow-listed Chinese phrases are emitted so internal table names,
SQL, column names, server addresses, error internals, or unverified draft text
can never leak through the progress stream.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.modules.workflow.audit.events_models import WorkflowEvent

TERMINAL_TASK_STATUSES: frozenset[str] = frozenset(
    {
        "completed",
        "partial",
        "incomplete",
        "failed",
        "cancelled",
        "awaiting_review",
        "waiting_user",
        "needs_clarification",
    }
)

# (stage, safe_chinese_message) keyed by allow-listed node_name for stage_started.
_STAGE_STARTED_BY_NODE: dict[str, tuple[str, str]] = {
    "state_extract_node": ("planning", "正在理解问题与会话上下文…"),
    "planner_node": ("planning", "正在规划分析路径…"),
    "planner_semantic_review_node": ("planning", "正在复核分析计划…"),
    "planner_terminal_node": ("planning", "正在整理答复…"),
    "planning_failure_node": ("planning", "正在整理无法分析的说明…"),
    "action_loop_node": ("planning", "正在执行分析步骤…"),
    "data_node": ("querying_data", "正在查询经营数据库…"),
    "knowledge_node": ("retrieving_knowledge", "正在检索相关公司制度文档…"),
    "searching_docs": ("retrieving_knowledge", "正在检索相关公司制度文档…"),
    "reviewer_node": ("composing_report", "正在核对数据与引用依据…"),
    "smart_router_node": ("composing_report", "正在评估分析结果完整度…"),
    "reviewing": ("composing_report", "正在核对数据与引用依据…"),
    "saving_result": ("saving_result", "正在校验并生成最终结果…"),
}

# Fallback allow-list keyed by details["stage"] (or node_name when it equals stage).
_STAGE_STARTED_BY_STAGE: dict[str, tuple[str, str]] = {
    "planning": ("planning", "正在规划分析路径…"),
    "querying_data": ("querying_data", "正在查询经营数据库…"),
    "searching_docs": ("retrieving_knowledge", "正在检索相关公司制度文档…"),
    "retrieving_knowledge": ("retrieving_knowledge", "正在检索相关公司制度文档…"),
    "reviewing": ("composing_report", "正在核对数据与引用依据…"),
    "composing_report": ("composing_report", "正在核对数据与引用依据…"),
    "saving_result": ("saving_result", "正在校验并生成最终结果…"),
}

_NODE_OBSERVATION_BY_NODE: dict[str, tuple[str, str]] = {
    "planner_node": ("planning", "分析路径规划完成"),
    "data_node": ("querying_data", "经营数据查询完成"),
    "knowledge_node": ("retrieving_knowledge", "相关文档检索完成"),
    "reviewer_node": ("composing_report", "数据与引用核对完成"),
}

# (normalized_status, safe_chinese_message, is_terminal)
_TRANSITION_BY_STATUS: dict[str, tuple[str, str, bool]] = {
    "retrying": ("retrying", "遇到临时波动，正在自动重试…", False),
    "waiting_user": ("waiting_user", "等待你确认后续操作", True),
    "needs_clarification": ("needs_clarification", "需要你补充更多信息", True),
    "awaiting_review": ("awaiting_review", "已提交人工审核，等待审批", True),
    "incomplete": ("incomplete", "分析未完成，已整理当前进展", True),
    "failed": ("failed", "分析未能完成", True),
    "cancelled": ("cancelled", "分析已取消", True),
}

_FINISHED_BY_STATUS: dict[str, tuple[str, str]] = {
    "completed": ("completed", "分析已完成"),
    "partial": ("partial", "分析已部分完成"),
    "incomplete": ("incomplete", "分析未完成，已整理当前进展"),
    "awaiting_review": ("awaiting_review", "已提交人工审核，等待审批"),
    "waiting_user": ("waiting_user", "等待你确认后续操作"),
    "needs_clarification": ("needs_clarification", "需要你补充更多信息"),
    "failed": ("failed", "分析未能完成"),
    "cancelled": ("cancelled", "分析已取消"),
}


@dataclass(frozen=True)
class TranslatedProgressEvent:
    """User-safe SSE payload derived purely from allow-listed event metadata."""

    event_id: int
    event_type: str
    stage: str | None
    status: str | None
    message: str
    created_at: str | None
    terminal: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "type": self.event_type,
            "stage": self.stage,
            "status": self.status,
            "message": self.message,
            "created_at": self.created_at,
            "terminal": self.terminal,
        }


def _iso_timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def translate_terminal_status(status: str | None) -> str:
    """Return a safe fixed Chinese summary for a terminal task status."""
    if status and status in _FINISHED_BY_STATUS:
        return _FINISHED_BY_STATUS[status][1]
    return "分析已结束"


def translate_workflow_event(event: WorkflowEvent) -> TranslatedProgressEvent | None:
    """Translate an allow-listed WorkflowEvent into a user-safe progress message.

    Any event type, node, stage, or status outside the explicit whitelist
    returns ``None`` and must not be sent to clients.
    """
    event_type = event.event_type
    created_at = _iso_timestamp(event.created_at)

    if event_type == "execution_claimed":
        return TranslatedProgressEvent(
            event_id=event.id,
            event_type="stage_started",
            stage="planning",
            status="running",
            message="任务已认领，正在准备分析…",
            created_at=created_at,
            terminal=False,
        )

    if event_type == "stage_started":
        node_name = event.node_name if isinstance(event.node_name, str) else None
        if node_name and node_name in _STAGE_STARTED_BY_NODE:
            stage, message = _STAGE_STARTED_BY_NODE[node_name]
            return TranslatedProgressEvent(
                event_id=event.id,
                event_type="stage_started",
                stage=stage,
                status="running",
                message=message,
                created_at=created_at,
                terminal=False,
            )
        details = event.details if isinstance(event.details, dict) else {}
        raw_stage = details.get("stage")
        stage_key = raw_stage if isinstance(raw_stage, str) else node_name
        if stage_key and stage_key in _STAGE_STARTED_BY_STAGE:
            stage, message = _STAGE_STARTED_BY_STAGE[stage_key]
            return TranslatedProgressEvent(
                event_id=event.id,
                event_type="stage_started",
                stage=stage,
                status="running",
                message=message,
                created_at=created_at,
                terminal=False,
            )
        return None

    if event_type == "node_observation":
        node_name = event.node_name if isinstance(event.node_name, str) else None
        if node_name and node_name in _NODE_OBSERVATION_BY_NODE:
            stage, message = _NODE_OBSERVATION_BY_NODE[node_name]
            return TranslatedProgressEvent(
                event_id=event.id,
                event_type="node_completed",
                stage=stage,
                status="running",
                message=message,
                created_at=created_at,
                terminal=False,
            )
        return None

    if event_type == "execution_transitioned":
        status_key = event.status if isinstance(event.status, str) else None
        if status_key and status_key in _TRANSITION_BY_STATUS:
            normalized_status, message, is_terminal = _TRANSITION_BY_STATUS[status_key]
            return TranslatedProgressEvent(
                event_id=event.id,
                event_type="status_changed",
                stage=None,
                status=normalized_status,
                message=message,
                created_at=created_at,
                terminal=is_terminal,
            )
        return None

    if event_type == "execution_finished":
        status_key = event.status if isinstance(event.status, str) else None
        if status_key and status_key in _FINISHED_BY_STATUS:
            normalized_status, message = _FINISHED_BY_STATUS[status_key]
            return TranslatedProgressEvent(
                event_id=event.id,
                event_type="task_finished",
                stage="completed",
                status=normalized_status,
                message=message,
                created_at=created_at,
                terminal=True,
            )
        return None

    return None
