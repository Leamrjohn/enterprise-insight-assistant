"""T11a: runtime tools a model calls by their own name, with no handler in an agent.

A runtime tool that declares model_text is shown to the model of every node whose
toolset holds it (workflow/orchestration/toolsets.py), so adding one never changes
an agent.  Its result only informs the model: report evidence still comes from
each node's own gated tools (run_sql, search_documents).
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from app.core.redaction import redact_tool_error, redact_tool_payload
from app.modules.runtime.tool_guard import outcome_of_failure
from app.modules.runtime.tool_loop import Handler, ToolReply, ToolSpec
from app.modules.runtime.tools.errors import classify_failure_category
from app.modules.runtime.tools.registry import default_registry
from pydantic import BaseModel


class _Result(Protocol):
    """The fields of analysis.tool_protocol.ToolOutput read here."""

    success: bool
    data: Any
    error: str | None
    error_code: str | None
    repairable: bool
    model_feedback: str | None


class _Toolset(Protocol):
    """analysis.tool_protocol.Toolset; runtime sits below analysis and cannot import it."""

    def names(self) -> tuple[str, ...]: ...

    def call(self, name: str, parameters: dict[str, Any]) -> Any: ...


def direct_tools(toolset: _Toolset) -> tuple[list[ToolSpec], dict[str, Handler]]:
    """The specs and handlers for the toolset's tools a model may call directly."""
    registry = default_registry()
    specs: list[ToolSpec] = []
    handlers: dict[str, Handler] = {}
    for name in toolset.names():
        definition = registry.get(name)
        if (
            definition is None
            or definition.kind != "runtime"
            or definition.model_text is None
        ):
            continue
        specs.append(ToolSpec.from_definition(definition))
        handlers[name] = _handler(toolset, name)
    return specs, handlers


def _handler(toolset: _Toolset, name: str) -> Handler:
    def handle(arguments: BaseModel) -> ToolReply:
        parameters = arguments.model_dump(mode="json", exclude_none=True)
        return reply_for(toolset.call(name, parameters))

    return handle


_COLLECTION_KEYS = (
    "rows",
    "evidences",
    "documents",
    "memories",
    "reports",
    "values",
    "metrics",
)


def _is_empty_result(plain: Any) -> bool:
    if plain is None or plain == {} or plain == []:
        return True
    if not isinstance(plain, dict):
        return False
    if plain.get("status") in ("empty", "insufficient_evidence"):
        return True
    collections = [plain[k] for k in _COLLECTION_KEYS if isinstance(plain.get(k), list)]
    return bool(collections) and all(len(c) == 0 for c in collections)


def reply_for(result: _Result) -> ToolReply:
    """What the model sees of one call, and how it counts in the tool loop."""
    if result.success:
        # Plain JSON for the model: Decimal("0.10") becomes "0.10", a date its ISO text.
        plain = json.loads(json.dumps(result.data, default=str))
        if _is_empty_result(plain):
            return ToolReply(
                {
                    "status": "empty",
                    "result": plain,
                    "note": "该条件下无数据，请勿重复相同查询。",
                },
                status="empty",
                retryable=False,
            )
        return ToolReply({"result": plain})
    outcome = outcome_of_failure(result)  # type: ignore[arg-type]
    # A hint helps only a call the model can repair; a denial shows just the error.
    raw_detail = (
        result.model_feedback or result.error
        if outcome == "repairable"
        else result.error
    )
    detail = redact_tool_error(raw_detail) if raw_detail is not None else None
    code = result.error_code or "tool_failed"
    field_errors = getattr(result, "field_errors", None)
    content: dict[str, Any] = {"error": detail}
    if outcome == "repairable" and field_errors:
        content["field_errors"] = redact_tool_payload(field_errors)
    return ToolReply(
        content,
        outcome,
        code,
        status="failed",
        retryable=False,
        failure_category=(
            "permission_or_circuit"
            if outcome == "denied"
            else "invalid_input"
            if outcome == "repairable"
            else classify_failure_category(code)
        ),
    )
