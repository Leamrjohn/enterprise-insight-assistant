"""Stable machine-readable result contract for every workflow node."""

from typing import Any, Literal

from app.modules.runtime.tools.errors import ErrorClass, classify
from pydantic import BaseModel, Field

NodeStatus = Literal[
    "succeeded",
    "no_matching_records",
    "insufficient_evidence",
    "retryable_error",
    "repairable_error",
    "denied",
    # Audit 3: stopped for a reason that is not a permission or scope denial.
    "failed",
    "cancelled",
]
RetryHint = Literal["retry", "repair", "stop"]


class NodeOutcome(BaseModel):
    status: NodeStatus
    output: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = None
    retry_hint: RetryHint = "stop"
    checkpoint_patch: dict[str, Any] = Field(default_factory=dict)


def stop_status(error_code: str | None) -> NodeStatus:
    """The status of a failure no one will retry: denied only for a denial code."""
    return "denied" if classify(error_code) is ErrorClass.DENIED else "failed"
