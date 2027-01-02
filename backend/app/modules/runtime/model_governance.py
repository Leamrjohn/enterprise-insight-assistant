"""Task-scoped model budget enforcement and privacy-safe call auditing."""

import json
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any
from uuid import uuid4

from app.core.config.snapshot import runtime_settings
from app.core.gateway.base import ToolCall, ToolChatResponse
from app.core.settings import MAX_LLM_TIMEOUT_SECONDS, get_settings
from app.db.clock import database_now
from app.modules.organizations.models import Company, CompanyMember
from app.modules.runtime.context.manifest import ContextManifest
from app.modules.runtime.context.policies.content_check import CONTENT_CHECK
from app.modules.runtime.context.policies.review import SEMANTIC_REVIEW_NODE
from app.modules.runtime.context.policies.state_extract import STATE_EXTRACT
from app.modules.runtime.context.policies.summary import SUMMARY
from app.modules.runtime.context.policies.unfinished_explanation import (
    UNFINISHED_EXPLANATION,
)
from app.modules.runtime.context_measurement import (
    context_usage,
    gateway_sections,
    take_declared_sections,
)
from app.modules.workflow.audit.events import (
    EVENT_TYPE_OUTPUT_REUSED,
    append_workflow_event,
    last_step_started_at,
    open_step,
    reused_call_ids,
    reused_outputs,
)
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.orm import Query, Session, aliased
from sqlalchemy.sql import ColumnElement

logger = logging.getLogger(__name__)

# Namespace key for Postgres pg_advisory_xact_lock(ns, company_id) on monthly budget.
_MONTHLY_BUDGET_LOCK_NAMESPACE = 0x4D42  # "MB"
_PLATFORM_LOCK_KEY = 0  # no company has this id

# Nodes with an allowance of their own, outside max_calls (M7c, C9, W4-4): the
# budget key holding it (0 on tasks without one) and the error once it is spent.
OWN_ALLOWANCES = {
    STATE_EXTRACT.node: ("state_extract_max_calls", "state extraction budget"),
    SUMMARY.node: ("summary_max_calls", "summary budget"),
    SEMANTIC_REVIEW_NODE: ("semantic_review_max_calls", "semantic review budget"),
    UNFINISHED_EXPLANATION.node: (
        "unfinished_explanation_max_calls",
        "unfinished explanation budget",
    ),
    CONTENT_CHECK.node: ("content_check_max_calls", "content check budget"),
}

# W4-4 (#325): nodes whose tokens also come from a dedicated pool outside
# max_total_tokens, so work nodes cannot consume them and a task stopped by
# max_total_tokens can still write its unfinished explanation.
OWN_TOKEN_ALLOWANCES = {
    UNFINISHED_EXPLANATION.node: (
        "unfinished_explanation_max_tokens",
        "unfinished explanation token budget",
    ),
    CONTENT_CHECK.node: (
        "content_check_max_tokens",
        "content check token budget",
    ),
}


def _own_allowance(budget: Mapping[str, Any], node: str) -> tuple[str, str] | None:
    entry = OWN_ALLOWANCES.get(node)
    # Semantic review predates its allowance: a snapshot frozen without the key
    # keeps counting those calls in max_calls instead of refusing every review.
    if entry is None or (node == SEMANTIC_REVIEW_NODE and entry[0] not in budget):
        return None
    return entry


def own_allowance_nodes(budget: Mapping[str, Any]) -> set[str]:
    """Nodes whose calls this task's frozen budget keeps out of max_calls."""
    return {node for node in OWN_ALLOWANCES if _own_allowance(budget, node)}


def own_token_allowance_nodes() -> set[str]:
    """Nodes whose tokens are tracked outside max_total_tokens."""
    return set(OWN_TOKEN_ALLOWANCES)


def _answer_calls(budget: Mapping[str, Any], usage: Mapping[str, Any]) -> int:
    calls_by_node = usage.get("calls_by_node") or {}
    return int(usage.get("calls", 0)) - sum(
        int(calls_by_node.get(node, 0)) for node in own_allowance_nodes(budget)
    )


def _shared_tokens(usage: Mapping[str, Any]) -> int:
    tokens_by_node = usage.get("tokens_by_node") or {}
    return max(
        0,
        int(usage.get("tokens", 0))
        - sum(int(tokens_by_node.get(node, 0)) for node in own_token_allowance_nodes()),
    )


# P2a: action_loop consolidates planner + data + knowledge into one node without
# raising the task's total max_calls/max_total_tokens/max_cost.  Downstream
# semantic_review / knowledge support check / reviewer always keep this reserve.
ACTION_LOOP_NODE_NAME = "action_loop"
ACTION_LOOP_RESERVED_DOWNSTREAM_CALLS = 3
ACTION_LOOP_RESERVED_DOWNSTREAM_TOKENS = 4000

# W4-3 (#341): how often a user may add a task's own budget once more, where the
# frozen budget keeps it, and which limits grow.
MAX_BUDGET_EXTENSIONS = 2
BUDGET_EXTENSION_KEY = "budget_extension"
_SEGMENT_KEYS = (
    "max_calls",
    "max_calls_per_node",
    "max_repairs",
    "max_total_tokens",
    "max_cost",
    "semantic_review_max_calls",
)


# Why a task stopped when a monthly cap refused: a smaller question does not lift it
# (#330).  The platform is not named, for a company may get to read its code.
MONTHLY_STOP_CODES = {
    "member": "member_monthly_budget_exhausted",
    "company": "company_monthly_budget_exhausted",
    "platform": "monthly_budget_exhausted",
}


class ModelBudgetExceeded(RuntimeError):
    """Stable, non-retryable signal: no model allowance is left, see ``layer``."""

    code = "model_budget_exhausted"

    def __init__(self, message: str, *, layer: str = "task") -> None:
        """``layer`` is whose limit refused: task, member, company or platform."""
        super().__init__(message)
        self.layer = layer
        self.code = MONTHLY_STOP_CODES.get(layer, self.code)


class ModelCallCancelled(RuntimeError):
    """Do not start another model operation after task cancellation."""

    code = "task_cancelled"


class ExecutionLeaseLost(ModelCallCancelled):
    """N-2: another worker now owns the task; this one must not spend or write."""

    code = "execution_fence_lost"


def refuse_unless_current(
    task: AnalysisTask, attempt: TaskExecutionAttempt, operation: str
) -> None:
    """N-2: raise unless ``attempt`` still owns the (row-locked) ``task``.

    A worker whose lease was taken over keeps running until it notices; every
    reservation checks here so it cannot spend money meanwhile.  The worker
    (workflow layer) records the refusal as an execution_write_rejected event.
    """
    if task.status == "running" and getattr(
        task, "active_execution_id", None
    ) == getattr(attempt, "execution_id", None):
        return
    raise ExecutionLeaseLost(operation)


CHAT_MESSAGE_OVERHEAD_TOKENS = 4


def _charged_tokens() -> ColumnElement[int]:
    """As record_model_call settles it: a call without a price keeps its reservation."""
    return case(
        (
            ModelCallRecord.billing_status == "settled",
            ModelCallRecord.prompt_tokens + ModelCallRecord.completion_tokens,
        ),
        else_=ModelCallRecord.reserved_prompt_tokens
        + ModelCallRecord.reserved_completion_tokens,
    )


def _answers_yet_to_reuse(scope: "ModelCallScope") -> Query[ModelCallRecord] | None:
    """#322: in the rerun of an interrupted step, the answers that run already paid
    for and this one has yet to reuse."""
    db, attempt = scope.db, scope.attempt
    previous = _interrupted_attempt(scope) if hasattr(db, "query") else None
    if previous is None:
        return None
    step = open_step(db, attempt_id=attempt.id)
    if step is None or step != open_step(db, attempt_id=previous.id):
        return None
    paid = db.query(ModelCallRecord).filter(
        ModelCallRecord.charge_kind != "local_resource"
    )
    if paid.filter(ModelCallRecord.execution_attempt_id == attempt.id).first():
        # Past the recorded answers, or asking something else: they may stay unused.
        return None
    return paid.filter(
        ModelCallRecord.execution_attempt_id == previous.id,
        ModelCallRecord.created_at > last_step_started_at(db, attempt_id=previous.id),
        ModelCallRecord.result_category == "success",
        ModelCallRecord.recorded_output.is_not(None),
        ModelCallRecord.model_call_id.not_in(
            reused_call_ids(db, attempt_id=attempt.id)
        ),
    )


def _usage_for_planning(scope: "ModelCallScope", task: AnalysisTask) -> dict[str, Any]:
    """#322: the usage to decide on more work with; never what a new call is held to.

    In the rerun of an interrupted step it is the usage the interrupted run saw here.
    Counting the answers yet to reuse refuses, for want of budget, work that is paid
    and done.
    """
    usage = dict(task.model_budget_usage or {})
    unused = _answers_yet_to_reuse(scope)
    if unused is None:
        return usage
    rows = (
        unused.with_entities(
            ModelCallRecord.node_name, func.count(), func.sum(_charged_tokens())
        )
        .group_by(ModelCallRecord.node_name)
        .all()
    )
    calls_by_node = dict(usage.get("calls_by_node") or {})
    for node, calls, tokens in rows:
        usage["calls"] -= calls
        calls_by_node[node] -= calls
        if node not in own_token_allowance_nodes():
            usage["tokens"] -= tokens
    return {**usage, "calls_by_node": calls_by_node}


def remaining_model_budget() -> tuple[int, int] | None:
    """Read remaining (answer_calls, tokens) for the active governed task, if any."""
    scope = _scope.get()
    if scope is None:
        return None
    task = scope.db.get(AnalysisTask, scope.task.id, populate_existing=True)
    if task is None:
        return None
    budget = task.model_budget_snapshot or {}
    usage = _usage_for_planning(scope, task)
    answer_calls = _answer_calls(budget, usage)
    tokens = _shared_tokens(usage)
    return (
        int(budget.get("max_calls", 0)) - answer_calls,
        int(budget.get("max_total_tokens", 0)) - tokens,
    )


def retry_round_fits(needed: Mapping[str, int], tokens: int) -> bool:
    """Whether the active task can still pay for a round: calls per node and tokens.

    Checks the task total, each node's own cap (a retry round usually hits
    max_calls_per_node first) and the token ceiling.  Outside a governed task: True.
    """
    scope = _scope.get()
    if scope is None:
        return True
    task = scope.db.get(AnalysisTask, scope.task.id, populate_existing=True)
    if task is None:
        return True
    budget = task.model_budget_snapshot or {}
    usage = _usage_for_planning(scope, task)
    calls_by_node = usage.get("calls_by_node") or {}
    if _answer_calls(budget, usage) + sum(needed.values()) > int(
        budget.get("max_calls", 0)
    ):
        return False
    if _shared_tokens(usage) + tokens > int(budget.get("max_total_tokens", 0)):
        return False
    node_cap = int(budget.get("max_calls_per_node", 0))
    return all(
        int(calls_by_node.get(node, 0)) + count <= node_cap
        for node, count in needed.items()
    )


@dataclass(frozen=True)
class CallSizes:
    """What a node's calls took of this task's token budget so far."""

    calls: int
    most_tokens: int
    # The most a reservation asked for beyond what the call was then charged.
    most_returned: int


def task_call_sizes() -> dict[str, CallSizes]:
    """Per node, the active task's answered calls; empty outside a governed task."""
    scope = _scope.get()
    if scope is None:
        return {}
    reserved = (
        ModelCallRecord.reserved_prompt_tokens
        + ModelCallRecord.reserved_completion_tokens
    )
    charged = _charged_tokens()
    unused = _answers_yet_to_reuse(scope)
    rows = (
        scope.db.query(
            ModelCallRecord.node_name,
            func.count(),
            func.max(charged),
            func.max(reserved - charged),
        )
        .filter(
            ModelCallRecord.task_id == scope.task.id,
            ModelCallRecord.result_category == "success",
            # Embedding and rerank rows share the table and spend no tokens.
            ModelCallRecord.charge_kind != "local_resource",
            *(
                []
                if unused is None
                else [
                    ModelCallRecord.id.not_in(unused.with_entities(ModelCallRecord.id))
                ]
            ),
        )
        .group_by(ModelCallRecord.node_name)
        .all()
    )
    return {node: CallSizes(*sizes) for node, *sizes in rows}


# shortcut: p90 tokens per call, measured on p3b-default-v9-r1 (model_call_records,
# task 5050-5440); recount if a node's prompt grows.
TOKENS_PER_CALL = {
    "planner": 2800,
    "semantic_review": 3000,
    "data": 2900,
    "knowledge": 2400,
    "reviewer": 3200,
}


def last_call_reserve(sizes: Mapping[str, CallSizes]) -> int:
    """The last call must fit as reserved, not as used, or the round is lost."""
    output = frozen_max_output_tokens(get_settings().llm_max_output_tokens)
    return max([output, *(seen.most_returned for seen in sizes.values())])


def extra_calls_fit(needed: Mapping[str, int], tokens: int) -> bool:
    """retry_round_fits for an optional call inside a node, and what must follow it.

    With RETRY_ESTIMATE_FROM_USAGE_ENABLED a task whose own calls are larger than
    ``tokens`` allows for needs more; never less, so this only refuses more.
    """
    if runtime_settings().retry_estimate_from_usage_enabled:
        sizes = task_call_sizes()
        measured = sum(
            (sizes[node].most_tokens if node in sizes else TOKENS_PER_CALL[node])
            * count
            for node, count in needed.items()
        )
        tokens = max(tokens, measured + last_call_reserve(sizes))
    return retry_round_fits(needed, tokens)


def compute_action_loop_budget(
    *, max_rounds: int, max_total_tokens: int
) -> tuple[int, int]:
    """Carve action-loop rounds and tokens from remaining task budget.

    Raises ModelBudgetExceeded before entering the loop when remaining budget
    cannot leave the downstream reserve for semantic review and Reviewer.
    """
    remaining = remaining_model_budget()
    if remaining is None:
        return max_rounds, max_total_tokens
    remaining_calls, remaining_tokens = remaining
    allowed_rounds = min(
        max_rounds, remaining_calls - ACTION_LOOP_RESERVED_DOWNSTREAM_CALLS
    )
    allowed_tokens = min(
        max_total_tokens, remaining_tokens - ACTION_LOOP_RESERVED_DOWNSTREAM_TOKENS
    )
    if allowed_rounds <= 0 or allowed_tokens <= 0:
        raise ModelBudgetExceeded(
            "action loop remaining task budget exhausted after downstream reserve"
        )
    return allowed_rounds, allowed_tokens


def frozen_max_output_tokens(default: int) -> int:
    """Use the task's frozen output reservation when a governed call is active."""
    scope = _scope.get()
    if scope is None:
        return default
    value = (scope.task.model_policy_snapshot or {}).get("max_output_tokens")
    return value if isinstance(value, int) and value > 0 else default


def frozen_timeout_seconds(default: int) -> int:
    """Use the task's bounded provider timeout while a governed call is active."""
    scope = _scope.get()
    if scope is None:
        return default
    value = (scope.task.model_policy_snapshot or {}).get("timeout_seconds")
    if not isinstance(value, int):
        return default
    if not 0 < value <= MAX_LLM_TIMEOUT_SECONDS:
        raise ValueError("frozen model timeout is outside the execution lease bound")
    return value


def frozen_tier_model(tier: str) -> str | None:
    """W3-2: the "provider:model" this task froze for a tier; None: the main model."""
    scope = _scope.get()
    if scope is None:
        return None
    tiers = (scope.task.model_policy_snapshot or {}).get("tier_models") or {}
    return tiers.get(tier)


def estimate_chat_prompt_tokens(
    token_counter: Callable[[str], int],
    prompt: str,
    system_prompt: str | None,
) -> int:
    """Reserve user and system content plus conservative chat-message framing."""
    contents = [prompt] if system_prompt is None else [system_prompt, prompt]
    return sum(token_counter(content) for content in contents) + (
        len(contents) * CHAT_MESSAGE_OVERHEAD_TOKENS
    )


@dataclass(frozen=True)
class ModelCallScope:
    db: Session
    task: AnalysisTask
    attempt: TaskExecutionAttempt
    node_name: str
    prompt_version: str | None = None
    is_repair: bool = False
    reserved_prompt_tokens: int = 0
    reserved_completion_tokens: int = 0
    model_call_id: str | None = None
    reserved_cost: Decimal | None = None
    price_table_version: str | None = None
    pricing_key: str | None = None
    charge_kind: str = "provider_model"
    record: ModelCallRecord | None = None
    # False only for work done after publication (the conversation summary),
    # when the task has no live execution any more.
    fenced: bool = True
    # W4-1: the answer an interrupted run of this step already got; use it, no call.
    reused_output: str | ToolChatResponse | None = None


_scope: ContextVar[ModelCallScope | None] = ContextVar("model_call_scope", default=None)
_fallback_models_tried: ContextVar[tuple[str, ...] | None] = ContextVar(
    "fallback_models_tried", default=None
)
_replaces_failed_tier: ContextVar[bool] = ContextVar(
    "replaces_failed_tier", default=False
)
_recorded_answer_only: ContextVar[bool] = ContextVar(
    "recorded_answer_only", default=False
)
_context_manifest: ContextVar[ContextManifest | None] = ContextVar(
    "context_manifest", default=None
)


@contextmanager
def model_context_scope(manifest: ContextManifest | None) -> Iterator[None]:
    """Every call reserved inside (a repair included) records this manifest."""
    token = _context_manifest.set(manifest)
    try:
        yield
    finally:
        _context_manifest.reset(token)


@contextmanager
def tier_fallback_scope() -> Iterator[None]:
    """W3-2: the main model redoes a call its tier's model just failed.

    Only here may a node go one over its own allowance.  A redelivery after a
    crash starts outside this scope, so it still cannot pay a second time.
    """
    token = _replaces_failed_tier.set(True)
    try:
        yield
    finally:
        _replaces_failed_tier.reset(token)


@contextmanager
def recorded_answer_scope() -> Iterator[None]:
    """#331: a call inside gets the answer the interrupted run was given, or
    ModelBudgetExceeded; it never makes a new one."""
    token = _recorded_answer_only.set(True)
    try:
        yield
    finally:
        _recorded_answer_only.reset(token)


@contextmanager
def model_call_scope(
    db: Session,
    *,
    task: AnalysisTask,
    attempt: TaskExecutionAttempt,
    node_name: str,
    prompt_version: str | None = None,
    is_repair: bool = False,
    fenced: bool = True,
) -> Iterator[None]:
    token = _scope.set(
        ModelCallScope(
            db,
            task,
            attempt,
            node_name=node_name,
            prompt_version=prompt_version,
            is_repair=is_repair,
            fenced=fenced,
        )
    )
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def model_node_scope(node_name: str, *, is_repair: bool = False) -> Iterator[None]:
    current = _scope.get()
    if current is None:
        yield
        return
    token = _scope.set(
        ModelCallScope(
            current.db,
            current.task,
            current.attempt,
            node_name=node_name,
            prompt_version=current.prompt_version,
            is_repair=is_repair,
        )
    )
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def fallback_chain_scope(initial_model: str) -> Iterator[None]:
    """Keep a bounded fallback chain within one logical gateway request."""
    if _fallback_models_tried.get() is not None:
        yield
        return
    token = _fallback_models_tried.set((initial_model,))
    try:
        yield
    finally:
        _fallback_models_tried.reset(token)


def next_fallback_model(current_model: str) -> str | None:
    """Return the next frozen fallback after a retryable provider failure only."""
    scope = _scope.get()
    if scope is None:
        return None
    policy = scope.task.model_policy_snapshot or {}
    maximum_attempts = max(1, int(policy.get("max_attempts", 1)))
    tried = _fallback_models_tried.get() or (current_model,)
    if len(tried) >= maximum_attempts:
        return None
    configured = policy.get("fallback_models") or []
    for candidate in configured:
        if isinstance(candidate, str) and candidate and candidate not in tried:
            _fallback_models_tried.set((*tried, candidate))
            return candidate
    return None


def _decimal(value: object) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _price_for_call(
    policy: dict,
    *,
    provider: str,
    model_name: str,
    parameters: dict,
) -> tuple[str | None, str | None, Decimal | None, Decimal | None]:
    """Match a frozen provider/model/parameter price entry, if one exists.

    A missing or malformed entry is deliberately not interpreted as a free call.
    The most-specific compatible parameter set wins, which lets one model have
    distinct prices for e.g. cached or reasoning modes without changing code.
    """
    pricing = policy.get("model_pricing") or {}
    entries = pricing.get("entries") or []
    candidates: list[tuple[int, dict]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("provider") != provider or entry.get("model_name") != model_name:
            continue
        required = entry.get("parameters") or {}
        if not isinstance(required, dict) or any(
            parameters.get(key) != value for key, value in required.items()
        ):
            continue
        candidates.append((len(required), entry))
    if not candidates:
        return None, None, None, None
    entry = max(candidates, key=lambda candidate: candidate[0])[1]
    prompt_price = _decimal(entry.get("prompt_per_1k"))
    completion_price = _decimal(entry.get("completion_per_1k"))
    if prompt_price is None or completion_price is None:
        return None, None, None, None
    version = pricing.get("version")
    price_id = entry.get("price_id")
    if (
        not isinstance(version, str)
        or not version
        or not isinstance(price_id, str)
        or not price_id
    ):
        return None, None, None, None
    return version, price_id, prompt_price, completion_price


def _resolve_served_model_price(
    policy: dict,
    *,
    served_model: str,
    parameters: dict,
) -> tuple[
    str | None, str | None, str | None, str | None, Decimal | None, Decimal | None
]:
    """Match an actual executed ``response.model`` against the frozen price table.

    Supports exact model name, provider-prefixed names (``deepseek/deepseek-chat``),
    or versioned suffixes (``MiniMax-M3.1-Flash-2026`` -> ``MiniMax-M3.1-Flash``).
    Unlisted models return all None so callers settle as ``unknown``, never 0.
    """
    pricing = policy.get("model_pricing") or {}
    version = pricing.get("version")
    entries = pricing.get("entries") or []
    if not isinstance(version, str) or not version:
        return None, None, None, None, None, None
    normalized = served_model.strip()
    bare_name = normalized.split("/", 1)[1] if "/" in normalized else normalized

    matches: list[tuple[int, int, dict]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_model = entry.get("model_name")
        entry_provider = entry.get("provider")
        if not isinstance(entry_model, str) or not isinstance(entry_provider, str):
            continue
        if bare_name == entry_model:
            match_rank = 2
        elif bare_name.startswith(f"{entry_model}-"):
            match_rank = 1
        else:
            continue
        required = entry.get("parameters") or {}
        if not isinstance(required, dict) or any(
            parameters.get(key) != value for key, value in required.items()
        ):
            continue
        matches.append((match_rank, len(required), entry))
    if not matches:
        return None, None, None, None, None, None
    best = max(matches, key=lambda item: (item[0], item[1]))[2]
    prompt_price = _decimal(best.get("prompt_per_1k"))
    completion_price = _decimal(best.get("completion_per_1k"))
    price_id = best.get("price_id")
    if (
        prompt_price is None
        or completion_price is None
        or not isinstance(price_id, str)
        or not price_id
    ):
        return None, None, None, None, None, None
    return (
        best["provider"],
        best["model_name"],
        version,
        price_id,
        prompt_price,
        completion_price,
    )


def _conservative_group_price(
    policy: dict,
    *,
    parameters: dict,
) -> tuple[str | None, str | None, Decimal | None, Decimal | None]:
    """Conservative max unit price across frozen entries when reserving a model group."""
    pricing = policy.get("model_pricing") or {}
    version = pricing.get("version")
    entries = pricing.get("entries") or []
    if not isinstance(version, str) or not version:
        return None, None, None, None
    best: tuple[Decimal, str, Decimal, Decimal] | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        required = entry.get("parameters") or {}
        if not isinstance(required, dict) or any(
            parameters.get(key) != value for key, value in required.items()
        ):
            continue
        prompt_price = _decimal(entry.get("prompt_per_1k"))
        completion_price = _decimal(entry.get("completion_per_1k"))
        price_id = entry.get("price_id")
        if (
            prompt_price is None
            or completion_price is None
            or not isinstance(price_id, str)
            or not price_id
        ):
            continue
        weight = prompt_price + completion_price
        if best is None or weight > best[0]:
            best = (weight, price_id, prompt_price, completion_price)
    if best is None:
        return None, None, None, None
    return version, best[1], best[2], best[3]


def _effective_cost(calls: Any = ModelCallRecord) -> Any:
    """What a call counts for: its cost, or its reservation until that is known."""
    return case(
        (calls.billing_status == "settled", func.coalesce(calls.cost, Decimal(0))),
        (
            calls.billing_status.in_(("reserved", "unknown")),
            func.coalesce(calls.reserved_cost, Decimal(0)),
        ),
        else_=Decimal(0),
    )


def _lock_monthly_budget(db: Session, key: int) -> None:
    """Serialize concurrent reservations under one cap until the next commit."""
    bind = getattr(db, "bind", None)
    if bind is None and hasattr(db, "get_bind"):
        try:
            bind = db.get_bind()
        except Exception:  # noqa: BLE001
            bind = None
    if bind is not None and getattr(bind.dialect, "name", None) == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :key)"),
            {"ns": _MONTHLY_BUDGET_LOCK_NAMESPACE, "key": key},
        )


def _month_spend(db: Session, *columns: Any) -> Any:
    """This month's calls, summed after ``columns``; the caller filters by task."""
    month_start = database_now(db).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    return (
        db.query(*columns, func.coalesce(func.sum(_effective_cost()), Decimal(0)))
        .select_from(ModelCallRecord)
        .join(AnalysisTask, ModelCallRecord.task_id == AnalysisTask.id)
        .filter(ModelCallRecord.created_at >= month_start)
    )


def _enforce_monthly_cap(
    db: Session,
    *,
    layer: str,
    limit: Decimal,
    pending: Decimal,
    company_id: int | None,
    counted: tuple[Any, ...],
) -> None:
    """Refuse the call when this month's ``counted`` calls leave no room for it.

    shortcut: 后续调用量增长后给 model_call_records 补 (task_id, created_at) 复合索引，
    平台汇总另需 created_at 索引；model_call_records.task_id 为非空外键，
    公司汇总不含无 company_id 的历史遗留任务。
    """
    # A cap of 0 also refuses a call without a price, which would add up to 0.
    if limit > 0:
        spent = _month_spend(db).filter(*counted).scalar()
        if Decimal(str(spent or 0)) + pending <= limit:
            return
    logger.warning(
        "model call refused by the %s monthly cost cap (company %s)", layer, company_id
    )
    raise ModelBudgetExceeded(
        f"{layer} monthly model cost budget exhausted", layer=layer
    )


def _enforce_company_monthly_budget(
    db: Session,
    *,
    company_id: int,
    pending_reserved_cost: Decimal,
    own_limit: Decimal | None = None,
) -> None:
    """The global company cap, or the company's own when that is tighter."""
    if not hasattr(db, "query"):
        # Lightweight unit-test fake DBs without SQL query support skip monthly DB sum.
        return
    _lock_monthly_budget(db, company_id)
    limit = get_settings().company_monthly_model_max_cost
    _enforce_monthly_cap(
        db,
        layer="company",
        limit=limit if own_limit is None else min(limit, own_limit),
        pending=pending_reserved_cost,
        company_id=company_id,
        counted=(AnalysisTask.company_id == company_id,),
    )


def _first_paid_attempt(task_id: Any, after: Any = 0, until: Any = None) -> Any:
    """W4-3: the execution of a task that its member pays for, in the budget
    segment of the attempts after ``after`` up to ``until``.

    Any later one is the system's own rerun: not counted, not held back.
    """
    paid = aliased(ModelCallRecord)
    return (
        select(func.min(paid.execution_attempt_id))
        .where(
            paid.task_id == task_id,
            paid.charge_kind == "provider_model",
            _effective_cost(paid) > 0,
            paid.execution_attempt_id > after,
            *(
                []
                if until is None
                else [or_(until.is_(None), paid.execution_attempt_id <= until)]
            ),
        )
        .scalar_subquery()
    )


def _member_calls(company_id: int) -> tuple[Any, ...]:
    """The calls of a company that count for the member who asked: one execution
    per budget segment, for each added segment was the member's own request."""
    # NULL where the task has no such segment, so its comparison matches no call.
    starts = [
        AnalysisTask.model_budget_snapshot[
            (BUDGET_EXTENSION_KEY, "after_attempts", index)
        ].as_integer()
        for index in range(MAX_BUDGET_EXTENSIONS)
    ]
    return (
        AnalysisTask.company_id == company_id,
        or_(
            *(
                ModelCallRecord.execution_attempt_id
                == _first_paid_attempt(AnalysisTask.id, after, until)
                for after, until in zip([0, *starts], [*starts, None], strict=True)
            )
        ),
    )


def company_month_spend(
    db: Session, *, company_id: int
) -> tuple[Decimal, dict[int, Decimal]]:
    """This month's spend as the caps count it: the company's, and per user."""
    total = _month_spend(db).filter(AnalysisTask.company_id == company_id).scalar()
    members = (
        _month_spend(db, AnalysisTask.user_id)
        .filter(*_member_calls(company_id))
        .group_by(AnalysisTask.user_id)
        .all()
    )
    return Decimal(total), {user_id: Decimal(spent) for user_id, spent in members}


def _enforce_company_layers(
    db: Session,
    *,
    task: AnalysisTask,
    company_id: int,
    pending: Decimal,
    attempt_id: int | None,
    approval_id: int | None,
) -> None:
    """W4-3: the company's cap, then the member's inside it (same lock).

    ``attempt_id`` is None for a budget segment that no execution has started.
    ``approval_id`` is set when an admin let this segment pass the member's cap.
    """
    own_limit, default_limit, member_limit = (
        db.query(
            Company.monthly_model_max_cost,
            Company.member_monthly_model_max_cost,
            CompanyMember.monthly_model_max_cost,
        )
        .outerjoin(
            CompanyMember,
            and_(
                CompanyMember.company_id == Company.id,
                CompanyMember.user_id == task.user_id,
            ),
        )
        .filter(Company.id == company_id)
        .one()
    )
    _enforce_company_monthly_budget(
        db,
        company_id=company_id,
        pending_reserved_cost=pending,
        own_limit=own_limit,
    )
    limit = default_limit if member_limit is None else member_limit
    if limit is None or approval_id is not None:
        return
    if attempt_id is not None and limit > 0:
        start = segment_after_attempt(task.model_budget_snapshot)
        paid_by = db.scalar(select(_first_paid_attempt(task.id, start)))
        if paid_by is not None and paid_by != attempt_id:
            return
    _enforce_monthly_cap(
        db,
        layer="member",
        limit=limit,
        pending=pending,
        company_id=company_id,
        counted=(*_member_calls(company_id), AnalysisTask.user_id == task.user_id),
    )


def _enforce_platform_monthly_budget(
    db: Session, *, company_id: int | None, pending: Decimal
) -> None:
    """W4-3: all companies together.  Last, for its lock stops every company."""
    _lock_monthly_budget(db, _PLATFORM_LOCK_KEY)
    try:
        _enforce_monthly_cap(
            db,
            layer="platform",
            limit=get_settings().platform_monthly_model_max_cost,
            pending=pending,
            company_id=company_id,
            counted=(),
        )
    except ModelBudgetExceeded:
        # Some nodes carry on without this call: do not hold the lock meanwhile.
        db.commit()
        # A company may get to read this text; only the log names the platform.
        raise ModelBudgetExceeded(
            "monthly model cost budget exhausted", layer="platform"
        ) from None


def segment_after_attempt(budget: Mapping[str, Any] | None) -> int:
    """W4-3 (#341): the last attempt before the current budget segment; 0 in the first."""
    added = (budget or {}).get(BUDGET_EXTENSION_KEY)
    return added["after_attempts"][-1] if added else 0


def segment_approval(budget: Mapping[str, Any] | None) -> int | None:
    """W4-3 (#341): the request that let the current segment pass its member's cap."""
    return ((budget or {}).get(BUDGET_EXTENSION_KEY) or {}).get("approval_id")


def segment_cost(budget: Mapping[str, Any]) -> Decimal:
    """What one more budget segment may cost at most: the task's original budget."""
    added = budget.get(BUDGET_EXTENSION_KEY)
    return Decimal(str((added["model"] if added else budget)["max_cost"]))


def segment_attempts(task: AnalysisTask) -> int:
    """How many attempts the current budget segment has had."""
    added = (task.model_budget_snapshot or {}).get(BUDGET_EXTENSION_KEY)
    return (task.attempt_count or 0) - (added["attempts_before"] if added else 0)


def budget_extensions_left(task: AnalysisTask) -> int:
    added = (task.model_budget_snapshot or {}).get(BUDGET_EXTENSION_KEY)
    return MAX_BUDGET_EXTENSIONS - (len(added["after_attempts"]) if added else 0)


def add_budget_segment(
    db: Session, *, task: AnalysisTask, approval_id: int | None = None
) -> None:
    """W4-3 (#341): add one more of the task's original budget, or refuse with
    ModelBudgetExceeded when a monthly cap has no room for all of it.

    ``approval_id``: the approved request that lifts the member's cap, and no
    other, for this segment only.

    The caller holds the task's row lock.  Nothing is set aside: every call is
    still checked against the monthly caps, so parallel segments cannot overspend,
    only stop early.
    """
    budget = dict(task.model_budget_snapshot)
    tools = dict(task.tool_budget_snapshot)
    added = budget.get(BUDGET_EXTENSION_KEY) or {
        # Not the calls a task makes once: state extraction, summary, explanation.
        "model": {key: budget[key] for key in _SEGMENT_KEYS if key in budget},
        "tools": tools,
        "after_attempts": [],
    }
    cost = segment_cost(budget)
    company_id = task.company_id
    # Before any change to the task: a platform refusal commits.
    if company_id is not None and get_settings().model_spend_layers_enabled:
        _enforce_company_layers(
            db,
            task=task,
            company_id=company_id,
            pending=cost,
            attempt_id=None,
            approval_id=approval_id,
        )
        _enforce_platform_monthly_budget(db, company_id=company_id, pending=cost)
    elif company_id is not None:
        _enforce_company_monthly_budget(
            db, company_id=company_id, pending_reserved_cost=cost
        )
    last_attempt = (
        db.query(func.max(TaskExecutionAttempt.id))
        .filter(TaskExecutionAttempt.task_id == task.id)
        .scalar()
    )
    for key, amount in added["model"].items():
        budget[key] = (
            format(Decimal(str(budget[key])) + cost, "f")
            if key == "max_cost"
            else budget[key] + amount
        )
    task.model_budget_snapshot = {
        **budget,
        BUDGET_EXTENSION_KEY: {
            **added,
            "after_attempts": [*added["after_attempts"], last_attempt],
            "attempts_before": task.attempt_count,
            # Written each time, so no segment inherits the one before's.
            "approval_id": approval_id,
        },
    }
    task.tool_budget_snapshot = {
        key: tools[key] + amount for key, amount in added["tools"].items()
    }


def _priced_cost(
    *,
    prompt_tokens: int,
    completion_tokens: int,
    prompt_price: Decimal | None,
    completion_price: Decimal | None,
) -> Decimal | None:
    if prompt_price is None or completion_price is None:
        return None
    return (
        Decimal(prompt_tokens) / Decimal(1000) * prompt_price
        + Decimal(completion_tokens) / Decimal(1000) * completion_price
    )


def _idempotency_key(
    scope: ModelCallScope,
    *,
    provider: str,
    model_name: str,
    parameters: Mapping[str, Any],
    request_identity: Any,
) -> str | None:
    """W4-1: this request of this step, named the same in every attempt."""
    if request_identity is None or not hasattr(scope.db, "query"):
        return None
    if scope.node_name == CONTENT_CHECK.node:
        # A key would also store its reply, which may echo the text it inspected.
        return None
    step = open_step(scope.db, attempt_id=scope.attempt.id)
    if step is None:
        return None
    # The time limit follows the time left, not what is asked.
    asked = {k: v for k, v in parameters.items() if k != "timeout_seconds"}
    parts = [scope.task.id, step, scope.node_name, provider, model_name]
    material = json.dumps([*parts, asked, request_identity], sort_keys=True)
    return sha256(material.encode("utf-8")).hexdigest()


def _interrupted_attempt(scope: ModelCallScope) -> TaskExecutionAttempt | None:
    """The attempt just before this one, if it crashed.

    One that failed may have failed because of its answers, so its rerun must ask
    again.
    """
    previous = (
        scope.db.query(TaskExecutionAttempt)
        .filter(
            TaskExecutionAttempt.task_id == scope.task.id,
            TaskExecutionAttempt.id < scope.attempt.id,
        )
        .order_by(TaskExecutionAttempt.id.desc())
        .first()
    )
    return previous if previous is not None and previous.status == "expired" else None


def _interrupted_run_answer(scope: ModelCallScope, key: str) -> ModelCallRecord | None:
    """The answer the interrupted attempt just before this one got to this request."""
    db, attempt = scope.db, scope.attempt
    previous = _interrupted_attempt(scope)
    if previous is None:
        return None
    # The same request may be made twice in a step: take its answers in order.
    used = reused_outputs(db, attempt_id=attempt.id, idempotency_key=key)
    return (
        db.query(ModelCallRecord)
        .filter(
            ModelCallRecord.execution_attempt_id == previous.id,
            ModelCallRecord.idempotency_key == key,
            ModelCallRecord.result_category == "success",
            ModelCallRecord.recorded_output.is_not(None),
        )
        .order_by(ModelCallRecord.id)
        .offset(used)
        .first()
    )


def _stored_output(output: str | ToolChatResponse) -> dict | None:
    """None for text PostgreSQL refuses: keeping an answer must not cost the task."""
    stored: dict = {"text": output if isinstance(output, str) else output.text}
    if isinstance(output, ToolChatResponse):
        stored["tool_calls"] = [asdict(call) for call in output.tool_calls]
    written = json.dumps(stored, ensure_ascii=False)
    if "\\u0000" in written or any("\ud800" <= char <= "\udfff" for char in written):
        return None
    return stored


def _restored_output(stored: dict) -> str | ToolChatResponse:
    if "tool_calls" not in stored:
        return stored["text"]
    return ToolChatResponse(
        text=stored["text"],
        tool_calls=tuple(ToolCall(**call) for call in stored["tool_calls"]),
    )


def reserve_model_call(
    *,
    provider: str,
    model_name: str,
    estimated_prompt_tokens: int = 0,
    reserved_completion_tokens: int = 0,
    pricing_parameters: dict | None = None,
    charge_kind: str = "provider_model",
    request_parts: Mapping[str, Any] | None = None,
    request_identity: Any = None,
) -> ModelCallScope | None:
    """Atomically consume a call slot before contacting an external provider.

    ``request_parts`` is what the gateway sends (prompt, system_prompt,
    messages, tools).  When the call site declared nothing, C2 splits it with
    ``gateway_sections`` here, so gateways need not import the measurement
    module (core must not import business modules).

    ``request_identity`` (JSON) is what else tells this request from another; a
    gateway that passes it must return ``reused_output`` when it is set.
    """
    scope = _scope.get()
    if scope is None:
        if _recorded_answer_only.get():
            raise ModelBudgetExceeded("no recorded answer")
        return None
    if provider == "local" and charge_kind == "provider_model":
        charge_kind = "simulation"
    layered = (
        charge_kind == "provider_model"
        and hasattr(scope.db, "query")
        and get_settings().model_spend_layers_enabled
    )
    task = scope.db.get(
        AnalysisTask, scope.task.id, with_for_update=True, populate_existing=True
    )
    if task is None:
        raise ModelBudgetExceeded("task disappeared")
    if task.status == "cancelled":
        raise ModelCallCancelled("task cancelled")
    if scope.fenced:
        refuse_unless_current(task, scope.attempt, "model_call")
    parameters = pricing_parameters or {}
    key = _idempotency_key(
        scope,
        provider=provider,
        model_name=model_name,
        parameters=parameters,
        request_identity=request_identity,
    )
    answered = _interrupted_run_answer(scope, key) if key is not None else None
    if answered is not None and answered.recorded_output is not None:
        take_declared_sections()  # they describe a call that is not made
        output = _restored_output(answered.recorded_output)
        append_workflow_event(
            scope.db,
            attempt=scope.attempt,
            company_id=task.company_id,
            event_type=EVENT_TYPE_OUTPUT_REUSED,
            node_name=scope.node_name,
            status="succeeded",
            details={
                "idempotency_key": key,
                "model_call_id": answered.model_call_id,
            },
        )
        scope.db.commit()  # and release the task row
        return replace(scope, reused_output=output)
    if _recorded_answer_only.get():
        raise ModelBudgetExceeded("no recorded answer")
    price_version, pricing_key, prompt_price, completion_price = _price_for_call(
        task.model_policy_snapshot or {},
        provider=provider,
        model_name=model_name,
        parameters=parameters,
    )
    if provider == "litellm" and prompt_price is None:
        # Reserve conservatively at the highest unit price in the frozen table
        # until LiteLLM returns the actual executed response.model.
        price_version, pricing_key, prompt_price, completion_price = (
            _conservative_group_price(
                task.model_policy_snapshot or {},
                parameters=parameters,
            )
        )
    if prompt_price is None:
        # ①-17: reserved at 0, so no cost limit stops this call.
        logger.warning(
            "Model %s:%s has no price; the model cost limits do not apply to this call",
            provider,
            model_name,
        )
    budget = task.model_budget_snapshot or {}
    usage = dict(task.model_budget_usage or {})
    calls_by_node = dict(usage.get("calls_by_node") or {})
    tokens_by_node = dict(usage.get("tokens_by_node") or {})
    calls = int(usage.get("calls", 0))
    node_calls = int(calls_by_node.get(scope.node_name, 0))
    tokens = int(usage.get("tokens", 0))
    node_tokens = int(tokens_by_node.get(scope.node_name, 0))
    shared_tokens = _shared_tokens(usage)
    repairs = int(usage.get("repairs", 0))
    current_cost = Decimal(str(usage.get("cost", "0")))
    current_reserved_cost = Decimal(str(usage.get("reserved_cost", "0")))
    own_allowance = _own_allowance(budget, scope.node_name)
    own_token_allowance = OWN_TOKEN_ALLOWANCES.get(scope.node_name)
    answer_calls = _answer_calls(budget, usage)
    if own_allowance is not None:
        allowance_key, name = own_allowance
        allowed = int(budget.get(allowance_key, 0))
        if node_calls >= allowed + (allowed > 0 and _replaces_failed_tier.get()):
            raise ModelBudgetExceeded(f"{name} exhausted")
    else:
        max_calls = int(budget.get("max_calls", 0))
        node_cap = int(budget.get("max_calls_per_node", 0))
        if scope.node_name == ACTION_LOOP_NODE_NAME:
            node_cap = max(node_cap, max_calls - ACTION_LOOP_RESERVED_DOWNSTREAM_CALLS)
        if answer_calls >= max_calls or node_calls >= node_cap:
            raise ModelBudgetExceeded("model call budget exhausted")
    reserved_tokens = estimated_prompt_tokens + reserved_completion_tokens
    reserved_cost = _priced_cost(
        prompt_tokens=estimated_prompt_tokens,
        completion_tokens=reserved_completion_tokens,
        prompt_price=prompt_price,
        completion_price=completion_price,
    )
    if own_token_allowance is not None:
        token_key, token_name = own_token_allowance
        if node_tokens + reserved_tokens > int(budget.get(token_key, 0)):
            raise ModelBudgetExceeded(f"{token_name} exhausted")
    elif shared_tokens + reserved_tokens > int(budget.get("max_total_tokens", 0)):
        raise ModelBudgetExceeded("model token budget exhausted")
    maximum_cost = Decimal(str(budget.get("max_cost", "0")))
    if (
        current_cost + current_reserved_cost + (reserved_cost or Decimal(0))
        > maximum_cost
    ):
        raise ModelBudgetExceeded("model cost budget exhausted")
    if scope.is_repair and repairs >= int(budget.get("max_repairs", 0)):
        raise ModelBudgetExceeded("model repair budget exhausted")
    company_id = getattr(task, "company_id", None)
    if layered and isinstance(company_id, int):
        _enforce_company_layers(
            scope.db,
            task=task,
            company_id=company_id,
            pending=reserved_cost or Decimal(0),
            attempt_id=scope.attempt.id,
            approval_id=segment_approval(budget),
        )
    elif charge_kind == "provider_model" and isinstance(company_id, int):
        _enforce_company_monthly_budget(
            scope.db,
            company_id=company_id,
            pending_reserved_cost=reserved_cost or Decimal(0),
        )
    calls_by_node[scope.node_name] = node_calls + 1
    if own_token_allowance is not None or "tokens_by_node" in usage:
        tokens_by_node[scope.node_name] = node_tokens + reserved_tokens
    usage.update(
        {
            "calls": calls + 1,
            "tokens": tokens + reserved_tokens,
            "repairs": repairs + int(scope.is_repair),
            "calls_by_node": calls_by_node,
            **({"tokens_by_node": tokens_by_node} if tokens_by_node else {}),
            "reserved_cost": str(current_reserved_cost + (reserved_cost or Decimal(0))),
        }
    )
    declared = take_declared_sections()
    fallback = (
        gateway_sections(**request_parts)
        if declared is None and request_parts is not None
        else None
    )
    manifest = _context_manifest.get()
    record = ModelCallRecord(
        model_call_id=str(uuid4()),
        task_id=task.id,
        execution_attempt_id=scope.attempt.id,
        node_name=scope.node_name,
        provider=provider,
        model_name=model_name,
        prompt_version=scope.prompt_version,
        model_parameters=parameters,
        price_table_version=price_version,
        pricing_key=pricing_key,
        charge_kind=charge_kind,
        billing_status="reserved",
        reserved_prompt_tokens=estimated_prompt_tokens,
        reserved_completion_tokens=reserved_completion_tokens,
        reserved_cost=reserved_cost,
        # C2: per-section token counts of what this call sends (names and
        # numbers only); see app/modules/runtime/context_measurement.py.
        resource_usage={"context_tokens": context_usage(declared, fallback)},
        # C3: same commit as the reservation, so a manifest that can't be
        # written stops the call before it is sent.
        context_policy=manifest.policy if manifest else None,
        context_manifest=manifest.to_record() if manifest else None,
        idempotency_key=key,
        result_category="reserved",
    )
    if layered:
        # Before the usage below is set: a refusal commits.
        _enforce_platform_monthly_budget(
            scope.db, company_id=company_id, pending=reserved_cost or Decimal(0)
        )
    task.model_budget_usage = usage
    scope.db.add(record)
    scope.db.commit()
    scope.db.refresh(task)
    return ModelCallScope(
        scope.db,
        task,
        scope.attempt,
        scope.node_name,
        scope.prompt_version,
        scope.is_repair,
        estimated_prompt_tokens,
        reserved_completion_tokens,
        record.model_call_id,
        reserved_cost,
        price_version,
        pricing_key,
        charge_kind,
        record,
    )


def reserve_local_resource_call(
    *,
    resource_kind: str,
    model_name: str,
    resource_usage: dict,
) -> ModelCallScope | None:
    """Persist a local embedding/rerank operation before execution.

    These are not provider-billed model calls and therefore do not consume the
    task's paid-model budget. They still need a durable identifier, timing, and
    an explicit local-resource cost basis.
    """
    scope = _scope.get()
    if scope is None:
        return None
    task = scope.db.get(
        AnalysisTask, scope.task.id, with_for_update=True, populate_existing=True
    )
    if task is None:
        raise ModelBudgetExceeded("task disappeared")
    if task.status == "cancelled":
        raise ModelCallCancelled("task cancelled")
    if scope.fenced:
        refuse_unless_current(task, scope.attempt, "local_resource_call")
    record = ModelCallRecord(
        model_call_id=str(uuid4()),
        task_id=task.id,
        execution_attempt_id=scope.attempt.id,
        node_name=scope.node_name,
        provider="local",
        model_name=model_name,
        prompt_version=scope.prompt_version,
        model_parameters={"resource_kind": resource_kind},
        charge_kind="local_resource",
        billing_status="reserved",
        resource_usage=resource_usage,
        result_category="reserved",
    )
    scope.db.add(record)
    scope.db.commit()
    return ModelCallScope(
        scope.db,
        task,
        scope.attempt,
        scope.node_name,
        scope.prompt_version,
        scope.is_repair,
        model_call_id=record.model_call_id,
        charge_kind="local_resource",
        record=record,
    )


def record_interrupted_call(scope: ModelCallScope | None, **call: Any) -> None:
    """W0-4: settle a call the task's time limit cut.  The cut statement may be the
    ledger's own, so nothing that fails here may take the place of the limit."""
    if scope is None:
        return
    with suppress(Exception):
        scope.db.rollback()
        record_model_call(
            scope,
            result_category="unexpected_error",
            error_code="task_deadline_exceeded",
            **call,
        )


def record_model_call(
    scope: ModelCallScope | None,
    *,
    provider: str,
    model_name: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    duration_ms: float = 0.0,
    result_category: str,
    error_code: str | None = None,
    prompt_template_id: str | None = None,
    prompt_hash: str | None = None,
    model_parameters: dict | None = None,
    resource_usage: dict | None = None,
    output: str | ToolChatResponse | None = None,
) -> None:
    if scope is None or scope.record is None:
        return
    record = scope.record
    task = scope.db.get(AnalysisTask, scope.task.id, with_for_update=True)
    if task is None:
        return
    persisted_record = scope.db.get(
        ModelCallRecord,
        record.id,
        populate_existing=True,
        with_for_update=True,
    )
    if not isinstance(persisted_record, ModelCallRecord):
        # Lightweight test doubles may not distinguish ORM classes. Production
        # sessions always reload the durable row before deciding to settle.
        persisted_record = record
    if persisted_record is None or persisted_record.billing_status != "reserved":
        return
    record = persisted_record
    usage = dict(task.model_budget_usage or {})
    settled = result_category == "success" and (
        prompt_tokens > 0 or completion_tokens > 0
    )
    # The reservation stores the *amount*, not individual unit prices. Resolve
    # the frozen entry again so actual provider usage can settle it exactly.
    effective_provider = provider
    effective_model = model_name
    matched_pricing_key: str | None = None
    served_model = (
        resource_usage.get("served_model") if isinstance(resource_usage, dict) else None
    )
    if provider == "litellm" and isinstance(served_model, str) and served_model.strip():
        (
            resolved_provider,
            resolved_model,
            _version,
            matched_pricing_key,
            prompt_price,
            completion_price,
        ) = _resolve_served_model_price(
            task.model_policy_snapshot or {},
            served_model=served_model,
            parameters=model_parameters or record.model_parameters,
        )
        if resolved_provider is not None and resolved_model is not None:
            effective_provider = resolved_provider
            effective_model = resolved_model
        else:
            # Unlisted response.model must stay unknown (never priced as 0).
            effective_model = served_model.strip()
            prompt_price = None
            completion_price = None
    else:
        _version, matched_pricing_key, prompt_price, completion_price = _price_for_call(
            task.model_policy_snapshot or {},
            provider=provider,
            model_name=model_name,
            parameters=model_parameters or record.model_parameters,
        )
    priced_cost = _priced_cost(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        prompt_price=prompt_price,
        completion_price=completion_price,
    )
    is_local_resource = scope.charge_kind in {"local_resource", "simulation"}
    # Only failures guaranteed not to have billed upstream (429 rate limit,
    # 4xx invalid request, pre-send ConnectError/ConnectTimeout) settle at 0.
    # Read timeouts, mid-stream disconnects, 5xx, and empty/malformed responses
    # stay unknown so uncertain spend is never hidden.
    is_zero_cost_failure = error_code in {
        "provider_rate_limited",
        "provider_connection_failed",
        "provider_request_invalid",
    }
    billing_status = (
        "settled"
        if (is_local_resource and result_category == "success")
        or (settled and priced_cost is not None)
        or is_zero_cost_failure
        else "unknown"
    )
    current_reserved_cost = Decimal(str(usage.get("reserved_cost", "0")))
    if billing_status == "settled":
        token_delta = (prompt_tokens - scope.reserved_prompt_tokens) + (
            completion_tokens - scope.reserved_completion_tokens
        )
        usage["tokens"] = max(0, int(usage.get("tokens", 0)) + token_delta)
        if scope.node_name in OWN_TOKEN_ALLOWANCES or "tokens_by_node" in usage:
            tokens_by_node = dict(usage.get("tokens_by_node") or {})
            if (
                scope.node_name in tokens_by_node
                or scope.node_name in OWN_TOKEN_ALLOWANCES
            ):
                tokens_by_node[scope.node_name] = max(
                    0, int(tokens_by_node.get(scope.node_name, 0)) + token_delta
                )
                usage["tokens_by_node"] = tokens_by_node
        usage["reserved_cost"] = str(
            max(Decimal(0), current_reserved_cost - (scope.reserved_cost or Decimal(0)))
        )
        settled_cost = (
            Decimal(0)
            if (is_local_resource or is_zero_cost_failure)
            else (priced_cost or Decimal(0))
        )
        usage["cost"] = str(Decimal(str(usage.get("cost", "0"))) + settled_cost)
    else:
        # A timeout or missing provider usage can still have been billed. Keep
        # the reservation charged and expose the uncertainty instead of making
        # it look like a zero-cost failure.
        usage["unknown_cost_calls"] = int(usage.get("unknown_cost_calls", 0)) + 1
    task.model_budget_usage = usage
    record.provider = effective_provider
    record.model_name = effective_model
    if matched_pricing_key is not None:
        record.pricing_key = matched_pricing_key
    record.prompt_template_id = prompt_template_id
    record.prompt_hash = prompt_hash
    record.model_parameters = model_parameters or record.model_parameters
    record.prompt_tokens = prompt_tokens
    record.completion_tokens = completion_tokens
    record.cost = (
        Decimal(0)
        if billing_status == "settled" and (is_local_resource or is_zero_cost_failure)
        else priced_cost
        if billing_status == "settled"
        else None
    )
    record.duration_ms = round(duration_ms)
    if resource_usage is not None:
        # Merge: keep what was stored at reservation (C2 context_tokens).
        record.resource_usage = {**(record.resource_usage or {}), **resource_usage}
    # Same commit as the settlement: an answer is paid for and kept, or neither.
    if output is not None and record.idempotency_key is not None:
        record.recorded_output = _stored_output(output)
    record.result_category = result_category
    record.error_code = error_code
    record.billing_status = billing_status
    record.settled_at = database_now(scope.db)
    scope.db.commit()


def mark_interrupted_calls_unknown(
    db: Session, *, task: AnalysisTask, now: datetime, **calls: Any
) -> None:
    """Settle the matching calls a dead worker left reserved.

    They may have been billed, so what they reserved stays charged.
    The caller holds the task's row lock and commits.
    """
    unsettled = (
        db.query(ModelCallRecord)
        .filter_by(task_id=task.id, billing_status="reserved", **calls)
        .with_for_update()
        .all()
    )
    if not unsettled:
        return
    usage = dict(task.model_budget_usage or {})
    usage["unknown_cost_calls"] = int(usage.get("unknown_cost_calls", 0)) + len(
        unsettled
    )
    task.model_budget_usage = usage
    for call in unsettled:
        call.billing_status = "unknown"
        call.result_category = "unknown"
        call.error_code = "execution_lease_expired_before_settlement"
        call.settled_at = now


def prompt_provenance(
    prompt: str,
    system_prompt: str | None,
    *,
    json_mode: bool,
    timeout_seconds: float | None = None,
    temperature: float | None = None,
    max_output_tokens: int | None = None,
) -> dict:
    """Return privacy-safe identifiers for the exact model request content."""
    system_text = system_prompt or ""
    template_hash = sha256(system_text.encode("utf-8")).hexdigest()
    request_hash = sha256(f"{system_text}\0{prompt}".encode()).hexdigest()
    parameters = {"json_mode": json_mode}
    for name, value in {
        "timeout_seconds": timeout_seconds,
        "temperature": temperature,
        "max_output_tokens": max_output_tokens,
    }.items():
        if value is not None:
            parameters[name] = value
    return {
        "prompt_template_id": f"system-sha256:{template_hash}",
        "prompt_hash": request_hash,
        "model_parameters": parameters,
    }
