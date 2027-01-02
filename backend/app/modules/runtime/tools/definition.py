"""T1: what the platform must know about a tool before it may run."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from app.modules.runtime.tools.permissions import DataClass, Permission
from pydantic import BaseModel

if TYPE_CHECKING:
    from app.modules.runtime.tools.evidence import Evidence

SideEffect = Literal["read", "write"]
# T13: low runs at once; medium waits for the initiator; high for an admin.
Risk = Literal["low", "medium", "high"]
# T3c: runtime tools really execute; a capability is what a model calls, run by
# the runtime tool it is backed_by (or, without one, by code reading only what the
# task already holds); a control tool only ends a tool loop.
ToolKind = Literal["runtime", "capability", "control"]
OnOverflow = Literal["reject", "truncate_rows"]
TimeoutCategory = Literal["fast_read", "slow_read", "slow_report", "write"]
# "in_process" runs the tool object inside the worker, for small fast tools;
# "mcp" runs it on the agent-tools service (M2b), which re-checks the signed context.
ALLOWED_TRANSPORTS = frozenset({"in_process", "mcp"})


@dataclass(frozen=True)
class ModelText:
    """T3b-2: what a model reads about a tool; rendered by ToolSpec.to_openai."""

    purpose: str
    when_to_use: str
    when_not_to_use: str
    example: dict[str, Any]
    common_errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    # "<name>/v<major>"; bump it whenever the input or output contract changes.
    contract_version: str
    input_model: type[BaseModel]
    # T7: required for runtime tools; capability and control tools run nothing
    # themselves, and the runtime tool a capability is backed_by is checked.
    permission: Permission | None = None
    data_class: DataClass | None = None
    side_effect: SideEffect = "read"
    # T13: required for a write tool, absent for a read tool.
    risk: Risk | None = None
    transport: str = "in_process"
    kind: ToolKind = "runtime"
    backed_by: str | None = None
    # A successful result must match output_model; to_evidence turns the
    # validated result into the shared Evidence every node reads.
    output_model: type[BaseModel] | None = None
    to_evidence: "Callable[[Any], list[Evidence]] | None" = None
    # Required for capability and control tools: the model only knows them by it.
    model_text: ModelText | None = None
    # T5: how long the worker waits for one execution; None uses
    # timeout_category settings or tool_server_timeout_seconds.
    timeout_ms: int | None = None
    timeout_category: TimeoutCategory | None = None
    # T5: a successful result larger than this is rejected, or for row results
    # cut to the rows that fit (truncate_rows) and marked truncated.
    max_result_tokens: int = 4_000
    on_overflow: OnOverflow = "reject"
