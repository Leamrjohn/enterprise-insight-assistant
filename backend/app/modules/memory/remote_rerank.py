"""Planner memory reranking through the tool service.

The cross-encoder stays loaded once, in agent-tools; the worker never loads it.
Any failure raises, and select_planner_memories then keeps keyword recall only.
"""

from time import time

from app.core.config.snapshot import runtime_settings
from app.modules.organizations.models import CompanyMember
from app.modules.runtime.tools.context import (
    RuntimeContext,
    document_scope_sha256,
    issue,
)
from app.modules.runtime.tools.mcp_client import call_tool
from sqlalchemy.orm import Session

RERANK_TIMEOUT_SECONDS = 5.0


class RemoteReranker:
    """The Reranker protocol, answered by the memory_rerank service tool."""

    def __init__(self, context: RuntimeContext, *, server: str, key: bytes) -> None:
        self._context = context
        self._server = server
        self._key = key

    def score(self, question: str, passages: list[str]) -> list[float]:
        reply = call_tool(
            self._server,
            "memory_rerank",
            {"question": question[:2000], "passages": passages},
            self._context,
            key=self._key,
            timeout_seconds=RERANK_TIMEOUT_SECONDS,
        )
        if not reply.success:
            raise RuntimeError(reply.error_code or "memory_rerank_failed")
        scores = (reply.data or {}).get("scores")
        if not isinstance(scores, list):
            raise TypeError("memory_rerank_malformed")
        return [float(score) for score in scores]


def planner_memory_reranker(
    db: Session,
    *,
    task_id: int,
    execution_id: str | None,
    company_id: int | None,
    user_id: int,
) -> RemoteReranker | None:
    """None when the tool service is off or there is no lease or membership to sign for."""
    settings = runtime_settings()
    if not settings.tool_service_enabled or company_id is None or not execution_id:
        return None
    membership = (
        db.query(CompanyMember)
        .filter(
            CompanyMember.company_id == company_id, CompanyMember.user_id == user_id
        )
        .one_or_none()
    )
    if membership is None:
        return None
    context = issue(
        task_id=task_id,
        execution_id=execution_id,
        logical_call_id=f"memory_rerank:{execution_id}",
        actor_id=user_id,
        authorized_role=membership.role,
        company_id=company_id,
        document_scope_sha256=document_scope_sha256(company_id, None),
        now=int(time()),
        ttl_seconds=settings.tool_context_ttl_seconds,
    )
    return RemoteReranker(
        context,
        server=settings.tool_server_url,
        key=settings.tool_context_signing_key.get_secret_value().encode(),
    )
