"""Single execution boundary for workflow tools."""

import random
import time as clock
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from time import perf_counter, time
from uuid import UUID, uuid4

from app.core import tracing
from app.core.config.snapshot import runtime_settings
from app.core.redaction import redact_tool_error, redact_tool_payload
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput
from app.modules.organizations.models import CompanyMember
from app.modules.runtime.content_check import dedupe_chunk_ids
from app.modules.runtime.model_governance import (
    ExecutionLeaseLost,
    ModelBudgetExceeded,
    ModelCallCancelled,
)
from app.modules.runtime.schemas import ToolBudget, ToolPolicy
from app.modules.runtime.tool_guard import (
    CIRCUIT_OPEN_CODE,
    BreakerStore,
    CircuitBreaker,
    InvocationFence,
    current_step_deadline,
    is_infrastructure_failure,
    record_outcome,
    shared_breaker_store,
    shared_invocation_fence,
)
from app.modules.runtime.tools import pipeline
from app.modules.runtime.tools.authorization import (
    current_member_allowed,
    current_member_denial_reason,
    documents_still_visible,
)
from app.modules.runtime.tools.context import (
    RuntimeContext,
    document_scope_sha256,
    issue,
)
from app.modules.runtime.tools.definition import ToolDefinition
from app.modules.runtime.tools.errors import classify
from app.modules.runtime.tools.evidence import sources_read
from app.modules.runtime.tools.mcp_client import call_tool
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.tools.result_size import fit_rows, result_tokens
from app.modules.runtime.writes.service import propose as propose_write
from app.modules.workflow.audit.events import append_workflow_event
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from celery.exceptions import SoftTimeLimitExceeded
from mcp.server import MCPServer
from pydantic import ValidationError
from sqlalchemy.orm import Session

# T4: an outage is retried once with jittered backoff (moved here from GuardedTool).
_RETRIES = 1
_BACKOFF_SECONDS = 0.5
# Cap Retry-After sleep when no step deadline was supplied by a caller/tool loop.
_DEFAULT_MAX_RETRY_WAIT_SECONDS = 5.0
_DEFAULT_BREAKER_STORE = object()

# Each denial tells the caller what to change; codes stay the machine contract.
DENY_MESSAGES = {
    "tool_not_allowlisted": "该工具不在本任务允许的工具列表中，请改用允许的工具。",
    "tool_schema_unregistered": "该工具没有登记参数契约，暂不可调用。",
    "tool_input_schema_invalid": "工具参数不符合契约：缺少必填项、类型错误或包含未定义参数。",
    "tool_budget_exhausted": "本任务的工具调用次数已用完，请基于已有结果作答或说明限制。",
    "tool_company_scope_missing": "调用缺少公司范围，请使用当前任务的公司。",
    "tool_company_scope_denied": "只能查询当前任务所属公司的数据。",
    "tool_current_authorization_denied": "当前用户已无权访问该公司数据。",
    "tool_document_scope_denied": "只能检索本任务冻结的文档范围。",
    "tool_result_too_large": "工具结果超过大小上限，请缩小查询范围。",
    "tool_document_current_authorization_denied": "部分文档已不再对当前用户可见。",
    "tool_task_missing": "任务记录不存在，无法继续调用工具。",
    "tool_unknown": "本任务没有登记这个工具，请改用已提供的工具。",
    "tool_output_contract_invalid": "工具返回的结果不符合契约，请稍后重试或说明限制。",
    "mcp_transport_unavailable": "工具服务暂时不可用，请基于已有结果作答或说明限制。",
    "tool_call_timeout": "工具调用超时，请基于已有结果作答或说明限制。",
    "tool_rate_limited": "工具请求触发限流，请稍后再试或说明限制。",
}
_GENERIC_DENY_MESSAGE = "工具调用不在已授权范围内。"
_FAILED_MESSAGE = "工具执行暂时不可用。"


def deny_message(code: str) -> str:
    return DENY_MESSAGES.get(code, _GENERIC_DENY_MESSAGE)


def _redact_output(output: ToolOutput) -> ToolOutput:
    """Enforce full redaction on error and feedback fields before returning/persisting."""
    if output.success:
        return output
    redacted_error = (
        redact_tool_error(output.error) if output.error is not None else None
    )
    redacted_feedback = (
        redact_tool_error(output.model_feedback)
        if output.model_feedback is not None
        else None
    )
    redacted_fields = (
        redact_tool_payload(output.field_errors)
        if output.field_errors is not None
        else None
    )
    return replace(
        output,
        status="failed",
        error=redacted_error,
        model_feedback=redacted_feedback,
        field_errors=redacted_fields,
    )


def call_service(
    server: str | MCPServer,
    name: str,
    parameters: dict,
    context: RuntimeContext,
    *,
    key: bytes,
    timeout_seconds: float,
    fence: InvocationFence | None = None,
    invocation_id: str | None = None,
) -> ToolOutput:
    """M2b: one call on the tool service; its failure is the answer, never retried locally."""
    reply = call_tool(
        server,
        name,
        parameters,
        context,
        key=key,
        timeout_seconds=timeout_seconds,
        fence=fence,
        invocation_id=invocation_id,
    )
    if reply.success:
        return ToolOutput(success=True, data=reply.data)
    code = reply.error_code or "mcp_response_malformed"
    # A tool's own failure brings its message; a refusal by the service does not.
    return _redact_output(
        ToolOutput(
            success=False,
            status="failed",
            error=reply.error or DENY_MESSAGES.get(code, _FAILED_MESSAGE),
            error_code=code,
            repairable=reply.repairable,
            model_feedback=reply.model_feedback,
            retry_after_seconds=reply.retry_after_seconds,
            timed_out=code == "tool_call_timeout",
            invocation_id=invocation_id,
        )
    )


def _rag_chunk_ids_metadata(tool_name: str, data: object) -> dict[str, list[int]]:
    """Save deduplicated retrieved chunk IDs in retrieval order for content_check."""
    if tool_name != "rag_search" or runtime_settings().content_check_mode == "off":
        return {}
    if not isinstance(data, dict):
        return {}
    evidences = data.get("evidences")
    if not isinstance(evidences, list):
        return {}
    ids = dedupe_chunk_ids(
        entry["chunk_id"]
        for entry in evidences
        if isinstance(entry, dict)
        and isinstance(entry.get("chunk_id"), int)
        and not isinstance(entry.get("chunk_id"), bool)
    )
    return {"chunk_ids": ids} if ids else {}


@dataclass(frozen=True)
class ToolRuntimeContext:
    task_id: int
    company_id: int | None
    allowed_document_ids: frozenset[int]


@dataclass
class ToolCall:
    """One call as it moves through the pipeline; earlier stages fill later fields."""

    tool: Tool
    input: ToolInput
    policy: ToolPolicy | None = None
    requested_parameter_keys: list[str] = field(default_factory=list)


class ToolGateway:
    """T3: the only entry for a task's tool calls: call(name, parameters).

    Tools are registered once by name; every call then runs the same pipeline.
    """

    def __init__(self, runtime: "ToolRuntime") -> None:
        self._runtime = runtime
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        # A node that runs again registers a fresh instance under the same name.
        self._tools[tool.name] = tool

    def call(self, name: str, parameters: dict) -> ToolOutput:
        tool = self._tools.get(name)
        if tool is None:
            return ToolOutput(
                success=False,
                error=deny_message("tool_unknown"),
                error_code="tool_unknown",
            )
        input = ToolInput(parameters=parameters)
        empty_scope = self._runtime.resolve_empty_document_scope(tool, input)
        if empty_scope is not None:
            return empty_scope
        return self._runtime.execute(tool, input)


class RuntimeTool(Tool):
    """Adapter that preserves the existing Tool protocol for Agents."""

    def __init__(self, gateway: ToolGateway, tool: Tool) -> None:
        self._gateway = gateway
        self._tool = tool

    @property
    def name(self) -> str:
        return self._tool.name

    @property
    def description(self) -> str:
        return self._tool.description

    def execute(self, input: ToolInput) -> ToolOutput:
        return self._gateway.call(self._tool.name, input.parameters)


class ToolRuntime:
    """Enforce frozen scope and emit a redacted audit trail around every Tool."""

    def __init__(
        self,
        *,
        db: Session,
        attempt: TaskExecutionAttempt,
        context: ToolRuntimeContext,
        tool_server: str | MCPServer | None = None,
        sleep: Callable[[float], None] = clock.sleep,
        clock_fn: Callable[[], float] = clock.monotonic,
        breaker_store: BreakerStore | None | object = _DEFAULT_BREAKER_STORE,
        fence: InvocationFence | None = None,
        step_timeout_seconds: float | None = None,
        step_deadline_monotonic: float | None = None,
    ) -> None:
        if context.task_id != attempt.task_id:
            raise ValueError("tool runtime task scope does not match execution attempt")
        self._db = db
        self._attempt = attempt
        self._context = context
        # None calls the configured service URL; tests pass an in-process server.
        self._tool_server = tool_server
        self._sleep = sleep
        self._clock = clock_fn
        # A4: default to process-shared in-memory breaker store (resettable in tests);
        # worker passes Redis; explicit None disables breakers when requested.
        self._breaker_store: BreakerStore | None = (
            shared_breaker_store()
            if breaker_store is _DEFAULT_BREAKER_STORE
            else breaker_store  # type: ignore[assignment]
        )
        self._fence = fence if fence is not None else shared_invocation_fence()
        self._step_timeout_seconds = step_timeout_seconds
        self._step_deadline_monotonic = step_deadline_monotonic
        self.gateway = ToolGateway(self)

    @property
    def attempt_id(self) -> int:
        return self._attempt.id

    def calls_left(self, tool_name: str | None = None) -> int:
        """How many more tool calls the task may make, for a call it can do without.

        With a name: of that tool's own allowance.
        """
        task = self._task()
        budget = ToolBudget.model_validate(task.tool_budget_snapshot)
        usage = task.tool_budget_usage or {}
        if tool_name is not None:
            used = (usage.get("calls_by_tool") or {}).get(tool_name, 0)
            return budget.max_calls_per_tool - int(used)
        return budget.max_calls - int(usage.get("calls", 0))

    def wrap(self, tool: Tool) -> RuntimeTool:
        self.gateway.register(tool)
        return RuntimeTool(self.gateway, tool)

    def resolve_empty_document_scope(
        self, tool: Tool, input: ToolInput
    ) -> ToolOutput | None:
        """Resolve an authorized no-resource case without executing a search."""
        if tool.name != "rag_search" or input.parameters.get("document_ids") != []:
            return None
        policy = ToolPolicy.model_validate(self._task().tool_policy_snapshot)
        if tool.name not in policy.allowed_tools:
            return self._deny(tool, "tool_not_allowlisted", {})
        denied = self._validate_current_authorization(tool)
        if denied is not None:
            return denied
        validated = self._validate_input(tool, input)
        if isinstance(validated, ToolOutput):
            return validated
        if validated.parameters.get("company_id") != self._context.company_id:
            return self._deny(tool, "tool_company_scope_denied", {})
        if self._context.allowed_document_ids:
            return self._deny(tool, "tool_document_scope_denied", {})
        append_workflow_event(
            self._db,
            attempt=self._attempt,
            company_id=self._context.company_id,
            event_type="knowledge_scope_empty",
            node_name="knowledge",
            status="insufficient_evidence",
            details={"reason_code": "frozen_document_scope_empty"},
        )
        self._db.commit()
        return ToolOutput(
            success=True,
            data={
                "status": "insufficient_evidence",
                "answer": "当前任务没有可用的文档证据，未执行文档检索。",
                "evidences": [],
            },
            evidence=[],
        )

    @staticmethod
    def _tool_contract_version(tool: Tool) -> str:
        definition = default_registry().get(tool.name)
        return definition.contract_version if definition else f"{tool.name}/v1"

    def _deny(
        self,
        tool: Tool,
        code: str,
        details: dict,
        *,
        message: str | None = None,
        field_errors: list[dict[str, str]] | None = None,
        repairable: bool = False,
        model_feedback: str | None = None,
    ) -> ToolOutput:
        details = redact_tool_payload({**details, "error_class": classify(code).value})
        append_workflow_event(
            self._db,
            attempt=self._attempt,
            company_id=self._context.company_id,
            event_type="tool_denied",
            tool_name=tool.name,
            status="denied",
            error_code=code,
            details=details,
        )
        self._db.add(
            ToolCallRecord(
                task_id=self._attempt.task_id,
                execution_attempt_id=self._attempt.id,
                tool_name=tool.name,
                tool_contract_version=self._tool_contract_version(tool),
                status="denied",
                error_code=code,
                error_class=details["error_class"],
                metadata_json=details,
            )
        )
        self._db.commit()
        return _redact_output(
            ToolOutput(
                success=False,
                status="failed",
                error=message or deny_message(code),
                error_code=code,
                repairable=repairable,
                retryable=False,
                model_feedback=model_feedback,
                field_errors=field_errors,
            )
        )

    @staticmethod
    def _requested_document_ids(tool_name: str, parameters: dict) -> list[int] | None:
        """Document IDs explicitly targeted by a document-reading tool."""
        if tool_name == "rag_search":
            ids = parameters.get("document_ids")
            return ids if isinstance(ids, list) else None
        if tool_name == "doc_read":
            doc_id = parameters.get("document_id")
            return [doc_id] if isinstance(doc_id, int) else None
        if tool_name == "doc_version_diff":
            doc_id = parameters.get("document_id")
            other_id = parameters.get("other_document_id")
            if isinstance(doc_id, int) and isinstance(other_id, int):
                return [doc_id, other_id]
            return None
        return None

    def _validate_scope(
        self, tool: Tool, input: ToolInput, policy: ToolPolicy
    ) -> ToolOutput | None:
        if tool.name not in policy.allowed_tools:
            return self._deny(tool, "tool_not_allowlisted", {})
        if tool.name == "rag_search":
            if (
                policy.require_company_scope
                and input.parameters.get("company_id") != self._context.company_id
            ):
                return self._deny(tool, "tool_company_scope_denied", {})
            document_ids = input.parameters.get("document_ids")
            if policy.require_frozen_document_scope and (
                not self._context.allowed_document_ids
                or not isinstance(document_ids, list)
                or not set(document_ids).issubset(self._context.allowed_document_ids)
            ):
                return self._deny(tool, "tool_document_scope_denied", {})
        if tool.name in {"doc_read", "doc_version_diff"}:
            requested = self._requested_document_ids(tool.name, input.parameters)
            if policy.require_frozen_document_scope and (
                not self._context.allowed_document_ids
                or requested is None
                or not set(requested).issubset(self._context.allowed_document_ids)
            ):
                return self._deny(tool, "tool_document_scope_denied", {})
        if (
            policy.require_company_scope
            and tool.name in {"sql_query", "template_query"}
            and self._context.company_id is None
        ):
            return self._deny(tool, "tool_company_scope_missing", {})
        return None

    def _validate_current_authorization(self, tool: Tool) -> ToolOutput | None:
        """Intersect frozen task scope with the initiator's current membership."""
        task = self._task()
        definition = default_registry().get(tool.name)
        if self._context.company_id is None:
            return self._deny(tool, "tool_current_authorization_denied", {})
        if not current_member_allowed(
            self._db,
            company_id=self._context.company_id,
            user_id=task.user_id,
            definition=definition,
        ):
            reason = current_member_denial_reason(
                self._db,
                company_id=self._context.company_id,
                user_id=task.user_id,
                definition=definition,
            )
            if reason == "inactive_user":
                message: str | None = "当前用户账号已停用，无权访问该公司数据。"
            elif reason == "not_company_member":
                message = "当前用户已不是该公司有效成员，无权访问该公司数据。"
            elif definition is not None and definition.permission:
                message = f"当前用户缺少所需权限（{definition.permission}），无权访问该公司数据。"
            else:
                message = None
            return self._deny(
                tool, "tool_current_authorization_denied", {}, message=message
            )
        return None

    @staticmethod
    def _on_service(name: str) -> bool:
        definition = default_registry().get(name)
        return (
            definition is not None
            and definition.transport != "in_process"
            and runtime_settings().tool_service_enabled
        )

    def _run(
        self,
        tool: Tool,
        input: ToolInput,
        logical_call_id: str,
        invocation_id: str | None = None,
    ) -> ToolOutput:
        """M2b: run the tool where the registry says; a service call never falls back."""
        definition = default_registry().get(tool.name)
        if definition is not None and definition.side_effect == "write":
            return self._propose_write(definition, input)
        if not self._on_service(tool.name):
            # In-process tools run on the caller thread so ContextVar scopes
            # (frozen config snapshot, model ledger, cancellation, lease) stay intact.
            return tool.execute(input)
        active_invocation = invocation_id or str(uuid4())
        return self._call_service(tool, input, logical_call_id, active_invocation)

    def _propose_write(
        self, definition: ToolDefinition, input: ToolInput
    ) -> ToolOutput:
        """T13: a write is only proposed here; tool.execute never runs."""
        task = self._task()
        assert self._context.company_id is not None, "authorization checked it"
        operation = propose_write(
            self._db,
            company_id=self._context.company_id,
            task_id=task.id,
            actor_id=task.user_id,
            definition=definition,
            # T11d: JSON form, so dates are stored (and hashed) as ISO strings.
            arguments=definition.input_model.model_validate(
                input.parameters
            ).model_dump(mode="json"),
        )
        return ToolOutput(
            success=True,
            data={
                "write_operation_id": operation.id,
                "status": operation.status,
                "error_code": operation.error_code,
            },
        )

    def _breakers(
        self, name: str
    ) -> tuple[CircuitBreaker | None, CircuitBreaker] | None:
        """T6: the service's breaker (shared by all) and the tool's, per company.

        One company's business database being down opens only that company's
        sql_query; the service being down opens the shared one.
        """
        if self._breaker_store is None:
            return None
        settings = runtime_settings()
        breaker_kwargs = {
            "threshold": settings.tool_breaker_failure_threshold,
            "window_seconds": settings.tool_breaker_window_seconds,
            "cooldown_seconds": settings.tool_breaker_cooldown_seconds,
            "probe_seconds": settings.tool_breaker_cooldown_seconds,
        }
        service = (
            CircuitBreaker("tool-service", self._breaker_store, **breaker_kwargs)
            if self._on_service(name)
            else None
        )
        dependency = CircuitBreaker(
            f"{name}:{self._context.company_id}", self._breaker_store, **breaker_kwargs
        )
        return service, dependency

    def circuit_open(self, name: str) -> ToolOutput | None:
        """T6: let a node fail fast before it spends model calls on a blocked tool.

        It only looks: taking the probe here would block the real call after it,
        and a recovered tool would never be let through.
        """
        return self._open_circuit(self._breakers(name), peek=True)

    @staticmethod
    def _open_circuit(
        breakers: tuple[CircuitBreaker | None, CircuitBreaker] | None,
        *,
        peek: bool = False,
    ) -> ToolOutput | None:
        if breakers is None:
            return None

        def is_open(breaker: CircuitBreaker) -> bool:
            return breaker.is_open() if peek else breaker.before_call() == "open"

        service, dependency = breakers
        if service is not None and is_open(service):
            message = "工具服务连续失败，已暂停调用，稍后会自动试探恢复。"
        elif is_open(dependency):
            message = "该工具依赖的数据连续不可用，已暂停调用，稍后会自动试探恢复。"
        else:
            return None
        return ToolOutput(
            success=False,
            status="failed",
            error=message,
            error_code=CIRCUIT_OPEN_CODE,
            retryable=False,
        )

    def _call_service(
        self,
        tool: Tool,
        input: ToolInput,
        logical_call_id: str,
        invocation_id: str | None = None,
    ) -> ToolOutput:
        settings = runtime_settings()
        return call_service(
            self._tool_server or settings.tool_server_url,
            tool.name,
            input.parameters,
            self._service_context(input, logical_call_id),
            key=settings.tool_context_signing_key.get_secret_value().encode(),
            timeout_seconds=self._timeout_ms(tool) / 1000,
            fence=self._fence,
            invocation_id=invocation_id,
        )

    def _service_context(
        self, input: ToolInput, logical_call_id: str
    ) -> RuntimeContext:
        """Sign who calls, for which task and documents; the service re-checks it all.

        The earlier stages already checked the same facts here; signing lets the
        service trust where the request came from, not what it may do.
        """
        task = self._task()
        membership = (
            self._db.query(CompanyMember)
            .filter(
                CompanyMember.company_id == self._context.company_id,
                CompanyMember.user_id == task.user_id,
            )
            .one_or_none()
        )
        if membership is None or self._context.company_id is None:
            raise RuntimeError("authorized tool context disappeared")
        return issue(
            task_id=self._attempt.task_id,
            execution_id=self._attempt.execution_id,
            logical_call_id=logical_call_id,
            actor_id=task.user_id,
            authorized_role=membership.role,
            company_id=self._context.company_id,
            document_scope_sha256=document_scope_sha256(
                self._context.company_id, input.parameters.get("document_ids")
            ),
            now=int(time()),
            ttl_seconds=runtime_settings().tool_context_ttl_seconds,
        )

    def _validate_current_document_scope(
        self, tool: Tool, input: ToolInput
    ) -> ToolOutput | None:
        """Require frozen documents to remain visible to the initiator."""
        if tool.name not in {"rag_search", "doc_read", "doc_version_diff"}:
            return None
        requested = self._requested_document_ids(tool.name, input.parameters)
        if not requested:
            return None
        assert self._context.company_id is not None, "the scope stage requires it"
        if not documents_still_visible(
            self._db,
            company_id=self._context.company_id,
            user_id=self._task().user_id,
            document_ids=requested,
        ):
            return self._deny(tool, "tool_document_current_authorization_denied", {})
        return None

    def _validate_input(self, tool: Tool, input: ToolInput) -> ToolInput | ToolOutput:
        definition = default_registry().get(tool.name)
        if definition is None:
            return self._deny(
                tool,
                "tool_schema_unregistered",
                {"parameter_keys": sorted(input.parameters)},
            )
        try:
            return ToolInput(
                parameters=definition.input_model.model_validate(
                    input.parameters
                ).model_dump()
            )
        except ValidationError as exc:
            field_errors = [
                {
                    "field": ".".join(map(str, err["loc"])) or "参数",
                    "expected": str(err["type"]),
                    "message": redact_tool_error(str(err["msg"])),
                }
                for err in exc.errors()[:5]
            ]
            summary = "；".join(
                f"{item['field']}({item['expected']}): {item['message']}"
                for item in field_errors
            )
            return self._deny(
                tool,
                "tool_input_schema_invalid",
                {
                    "parameter_keys": sorted(input.parameters),
                    "schema": definition.contract_version,
                },
                field_errors=field_errors,
                repairable=True,
                model_feedback=f"参数格式错误：{summary}" if summary else None,
            )

    def _with_server_parameters(
        self, tool: Tool, input: ToolInput, policy: ToolPolicy
    ) -> ToolInput:
        """Attach policy-only controls after untrusted input was normalized."""
        if tool.name == "rag_search":
            return ToolInput(
                parameters={
                    **input.parameters,
                    "_runtime_database_timeout_ms": policy.rag_database_timeout_ms,
                }
            )
        if tool.name != "sql_query":
            return input
        return ToolInput(
            parameters={
                **input.parameters,
                "_runtime_timeout_ms": policy.sql_statement_timeout_ms,
            }
        )

    @staticmethod
    def _timeout_ms(tool: Tool) -> int:
        definition = default_registry().get(tool.name)
        settings = runtime_settings()
        base_seconds = settings.tool_server_timeout_seconds
        if definition is not None:
            if definition.timeout_ms is not None:
                return definition.timeout_ms
            if definition.timeout_category == "fast_read":
                timeout_s = (
                    settings.tool_fast_timeout_seconds
                    if settings.tool_fast_timeout_seconds is not None
                    else base_seconds
                )
                return round(timeout_s * 1000)
            if definition.timeout_category in ("slow_read", "slow_report"):
                return round(settings.tool_slow_timeout_seconds * 1000)
            if (
                definition.timeout_category == "write"
                or definition.side_effect == "write"
            ):
                timeout_s = (
                    settings.tool_write_timeout_seconds
                    if settings.tool_write_timeout_seconds is not None
                    else base_seconds
                )
                return round(timeout_s * 1000)
        return round(base_seconds * 1000)

    def _note_overrun(self, tool: Tool, duration_ms: int) -> None:
        """T5: far past its timeout means the tool's own timeout did not hold."""
        timeout_ms = self._timeout_ms(tool)
        if duration_ms <= timeout_ms * 1.5:
            return
        # The answer came back, so it is kept; the event is for whoever runs the tool.
        append_workflow_event(
            self._db,
            attempt=self._attempt,
            company_id=self._context.company_id,
            event_type="tool_timeout_overrun",
            tool_name=tool.name,
            status="observed",
            details={"duration_ms": duration_ms, "timeout_ms": timeout_ms},
        )

    @staticmethod
    def _limit_size(
        tool: Tool, result: ToolOutput
    ) -> tuple[ToolOutput, dict[str, object]]:
        """T5: cut rows or reject a successful result over its token limit."""
        definition = default_registry().get(tool.name)
        if definition is None:
            return result, {}
        limit = definition.max_result_tokens
        tokens = result_tokens(result.data)
        if tokens <= limit:
            return result, {"result_tokens": tokens, "result_truncated": False}
        data = result.data
        if (
            definition.on_overflow == "truncate_rows"
            and isinstance(data, dict)
            and isinstance(data.get("rows"), list)
        ):
            data = fit_rows(data, limit)
            return replace(result, data=data), {
                "result_tokens": result_tokens(data),
                "result_truncated": True,
            }
        return ToolOutput(
            success=False,
            error=deny_message("tool_result_too_large"),
            error_code="tool_result_too_large",
            repairable=True,
            model_feedback=(
                f"结果约 {tokens} token，超过上限 {limit}。"
                "请缩小范围：减少文档、缩短时间段或增加筛选条件。"
            ),
        ), {"result_tokens": tokens, "result_truncated": False}

    @staticmethod
    def _with_evidence(tool: Tool, result: ToolOutput) -> ToolOutput:
        """Check a successful result against its contract and attach its Evidence."""
        definition = default_registry().get(tool.name)
        if definition is None or definition.output_model is None:
            return result
        try:
            output = definition.output_model.model_validate(result.data)
        except ValidationError:
            # A tool that broke its own contract is a defect, not the caller's error.
            return ToolOutput(
                success=False,
                status="failed",
                error=deny_message("tool_output_contract_invalid"),
                error_code="tool_output_contract_invalid",
                retryable=False,
            )
        if definition.to_evidence is None:
            return result
        return replace(result, evidence=definition.to_evidence(output))

    def _task(self) -> AnalysisTask:
        task = self._db.get(AnalysisTask, self._attempt.task_id)
        if task is None:
            raise RuntimeError("tool runtime task disappeared")
        return task

    def _reserve_call(self, tool: Tool) -> ToolOutput | None:
        task = self._db.get(
            AnalysisTask,
            self._attempt.task_id,
            with_for_update=True,
            populate_existing=True,
        )
        if task is None:
            return self._deny(tool, "tool_task_missing", {})
        # N-2: a worker whose lease was taken over calls no more tools.
        if not (
            task.status == "running"
            and getattr(task, "active_execution_id", None)
            == getattr(self._attempt, "execution_id", None)
        ):
            return self._deny(tool, ExecutionLeaseLost.code, {})
        budget = ToolBudget.model_validate(task.tool_budget_snapshot)
        usage = dict(task.tool_budget_usage or {})
        calls_by_tool = dict(usage.get("calls_by_tool") or {})
        calls = int(usage.get("calls", 0))
        tool_calls = int(calls_by_tool.get(tool.name, 0))
        if calls >= budget.max_calls or tool_calls >= budget.max_calls_per_tool:
            return self._deny(tool, "tool_budget_exhausted", {})
        calls_by_tool[tool.name] = tool_calls + 1
        task.tool_budget_usage = {"calls": calls + 1, "calls_by_tool": calls_by_tool}
        self._db.commit()
        return None

    def execute(self, tool: Tool, input: ToolInput) -> ToolOutput:
        with tracing.span(
            f"tool.{tool.name}",
            attributes={
                "tool.name": tool.name,
                "tool.version": getattr(tool, "version", None),
            },
        ) as current:
            output = self._execute(tool, input)
            tracing.set_attributes(
                current, {"tool.outcome": getattr(output, "outcome", None)}
            )
            return output

    def _execute(self, tool: Tool, input: ToolInput) -> ToolOutput:
        return pipeline.run(self._stages(), ToolCall(tool=tool, input=input))

    def _stages(self) -> list[tuple[str, pipeline.Stage]]:
        return [
            ("allowlist", self._stage_allowlist),
            ("current_authorization", self._stage_current_authorization),
            ("input_schema", self._stage_input_schema),
            ("scope", self._stage_scope),
            ("document_visibility", self._stage_document_visibility),
            ("server_parameters", self._stage_server_parameters),
            ("budget", self._stage_budget),
            ("execute", self._stage_execute),
        ]

    def _stage_allowlist(self, call: ToolCall) -> ToolOutput | None:
        call.policy = ToolPolicy.model_validate(self._task().tool_policy_snapshot)
        if call.tool.name not in call.policy.allowed_tools:
            return self._deny(call.tool, "tool_not_allowlisted", {})
        return None

    def _stage_current_authorization(self, call: ToolCall) -> ToolOutput | None:
        return self._validate_current_authorization(call.tool)

    def _stage_input_schema(self, call: ToolCall) -> ToolOutput | None:
        validated = self._validate_input(call.tool, call.input)
        if isinstance(validated, ToolOutput):
            return validated
        call.input = validated
        return None

    def _stage_scope(self, call: ToolCall) -> ToolOutput | None:
        assert call.policy is not None, "the allowlist stage loads the policy"
        return self._validate_scope(call.tool, call.input, call.policy)

    def _stage_document_visibility(self, call: ToolCall) -> ToolOutput | None:
        return self._validate_current_document_scope(call.tool, call.input)

    def _stage_server_parameters(self, call: ToolCall) -> ToolOutput | None:
        assert call.policy is not None, "the allowlist stage loads the policy"
        call.requested_parameter_keys = sorted(call.input.parameters)
        call.input = self._with_server_parameters(call.tool, call.input, call.policy)
        # Audit 16: the database must give up before the tool wait does, or a slow
        # query comes back looking like a tool-service outage.
        parameters = call.input.parameters
        database_ms = parameters.get(
            "_runtime_timeout_ms", parameters.get("_runtime_database_timeout_ms")
        )
        definition = default_registry().get(call.tool.name)
        declared_ms = definition.timeout_ms if definition is not None else None
        if database_ms is not None and declared_ms and database_ms >= declared_ms:
            code = (
                "sql_timeout_policy_invalid"
                if call.tool.name == "sql_query"
                else "rag_timeout_policy_invalid"
            )
            return ToolOutput(success=False, error=_FAILED_MESSAGE, error_code=code)
        return None

    def _stage_budget(self, call: ToolCall) -> ToolOutput | None:
        return self._reserve_call(call.tool)

    def _retry_remaining_seconds(self, fallback_deadline: float) -> float:
        """Compute remaining time budget for Retry-After / backoff wait."""
        remaining_bounds: list[float] = []
        scoped = current_step_deadline()
        if scoped is not None:
            scope_deadline, scope_clock = scoped
            remaining_bounds.append(scope_deadline - scope_clock())
        if self._step_deadline_monotonic is not None:
            remaining_bounds.append(self._step_deadline_monotonic - self._clock())
        if self._step_timeout_seconds is not None:
            remaining_bounds.append(fallback_deadline - self._clock())
        if not remaining_bounds:
            remaining_bounds.append(fallback_deadline - self._clock())
        return min(remaining_bounds)

    def _stage_execute(self, call: ToolCall) -> ToolOutput:
        """T4: one logical call; an outage is retried for read tools within step limit.

        The budget stage already ran, so a retry is not charged again.
        Write operations never blind-retry on timeout/infra failure.
        """
        definition = default_registry().get(call.tool.name)
        is_read_tool = definition is None or definition.side_effect == "read"
        fallback_budget = (
            max(0.0, float(self._step_timeout_seconds))
            if self._step_timeout_seconds is not None
            else _DEFAULT_MAX_RETRY_WAIT_SECONDS
        )
        fallback_deadline = self._clock() + fallback_budget
        logical_call_id = uuid4()
        output = self._execute_once(call, logical_call_id, attempt_no=1)
        for retry in range(_RETRIES):
            if not is_read_tool:
                break
            # An open circuit is INFRA too, but trying again at once cannot help.
            if (
                not is_infrastructure_failure(output)
                or output.error_code == CIRCUIT_OPEN_CODE
            ):
                break
            backoff = _BACKOFF_SECONDS * (2**retry) * random.uniform(0.8, 1.2)
            retry_after = output.retry_after_seconds
            wait_seconds = (
                max(backoff, retry_after)
                if retry_after is not None and retry_after > 0
                else backoff
            )
            remaining = self._retry_remaining_seconds(fallback_deadline)
            if remaining <= 0 or wait_seconds > remaining:
                break
            if wait_seconds > 0:
                self._sleep(wait_seconds)
            if self._retry_remaining_seconds(fallback_deadline) <= 0:
                break
            output = self._execute_once(call, logical_call_id, attempt_no=retry + 2)
        if not output.success:
            return replace(_redact_output(output), retryable=False)
        return output

    def _execute_once(
        self, call: ToolCall, logical_call_id: UUID, *, attempt_no: int
    ) -> ToolOutput:
        tool, input = call.tool, call.input
        invocation_id = str(uuid4())
        breakers = self._breakers(tool.name)
        blocked = self._open_circuit(breakers)
        append_workflow_event(
            self._db,
            attempt=self._attempt,
            company_id=self._context.company_id,
            event_type="tool_started",
            tool_name=tool.name,
            status="running",
            details={"parameter_keys": call.requested_parameter_keys},
        )
        self._db.commit()
        started = perf_counter()
        task_stop: ModelBudgetExceeded | ModelCallCancelled | None = None
        try:
            # An open circuit answers for the tool: it is not called at all.
            result = blocked or self._run(
                tool, input, str(logical_call_id), invocation_id
            )
            if not isinstance(result, ToolOutput):
                raise TypeError("tool returned an invalid result contract")
        except (ModelBudgetExceeded, ModelCallCancelled) as stop:
            # The whole task is stopping: keep the receipt, then let the signal through.
            task_stop = stop
            result = ToolOutput(
                success=False,
                status="failed",
                error="任务已停止。",
                error_code=stop.code,
                retryable=False,
            )
        except SoftTimeLimitExceeded:
            raise  # N-7: the task deadline ends the task; never a tool/plan failure
        except Exception:  # noqa: BLE001 - Persist a failed tool receipt without exception text.
            result = ToolOutput(
                success=False,
                status="failed",
                error="工具执行暂时不可用。",
                error_code="tool_runtime_unexpected_error",
                retryable=False,
            )
        if self._fence.is_void(invocation_id) and not result.timed_out:
            self._fence.accept_or_discard(invocation_id, result)
            append_workflow_event(
                self._db,
                attempt=self._attempt,
                company_id=self._context.company_id,
                event_type="tool_late_result_discarded",
                tool_name=tool.name,
                status="discarded",
                error_code="tool_call_timeout",
                details={"invocation_id": invocation_id},
            )
            result = ToolOutput(
                success=False,
                status="failed",
                error=deny_message("tool_call_timeout"),
                error_code="tool_call_timeout",
                retryable=False,
                timed_out=True,
                invocation_id=invocation_id,
            )
        size: dict[str, object] = {}
        if result.success:
            result, size = self._limit_size(tool, result)
        if result.success:
            result = self._with_evidence(tool, result)
        result = _redact_output(result)
        if breakers is not None and blocked is None:
            record_outcome(*breakers, result)
        duration_ms = round((perf_counter() - started) * 1000)
        self._note_overrun(tool, duration_ms)
        details: dict[str, object] = {"duration_ms": duration_ms, **size}
        if result.success and isinstance(result.data, dict):
            rows = result.data.get("rows")
            if isinstance(rows, list):
                details["row_count"] = len(rows)
            details["result_status"] = result.data.get("status", "ready")
        error_class = None if result.success else classify(result.error_code).value
        if error_class is not None:
            details["error_class"] = error_class
        append_workflow_event(
            self._db,
            attempt=self._attempt,
            company_id=self._context.company_id,
            event_type="tool_completed" if result.success else "tool_failed",
            tool_name=tool.name,
            status="succeeded" if result.success else "failed",
            error_code=result.error_code,
            details=redact_tool_payload(details),
            duration_ms=duration_ms,
        )
        self._db.add(
            ToolCallRecord(
                task_id=self._attempt.task_id,
                execution_attempt_id=self._attempt.id,
                tool_name=tool.name,
                tool_contract_version=self._tool_contract_version(tool),
                status="succeeded" if result.success else "failed",
                error_code=result.error_code,
                duration_ms=duration_ms,
                logical_call_id=logical_call_id,
                attempt_no=attempt_no,
                error_class=error_class,
                metadata_json=redact_tool_payload(
                    {
                        **{k: v for k, v in details.items() if k != "duration_ms"},
                        **(
                            sources_read(tool.name, result.data)
                            if result.success
                            else {}
                        ),
                        **(
                            _rag_chunk_ids_metadata(tool.name, result.data)
                            if result.success
                            else {}
                        ),
                    }
                ),
            )
        )
        self._db.commit()
        if task_stop is not None:
            raise task_stop
        return result
