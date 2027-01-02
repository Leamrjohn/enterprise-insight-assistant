"""What protects a tool from its own outages: a circuit breaker and a switch.

ToolRuntime retries (T4) and consults the breakers (T6), so every attempt and
every refusal leaves an audit record.

A breaker counts only infrastructure failures.  A model's bad SQL says nothing
about the database, so it must never open the circuit.  None of this decides
permissions: every guarded tool still sits behind ToolRuntime.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, Protocol, TypeVar, cast

from app.core.redaction import redact_tool_error
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput
from app.modules.runtime.tools.errors import ErrorClass, Outcome, classify
from celery.exceptions import SoftTimeLimitExceeded

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

CIRCUIT_OPEN_CODE = "tool_circuit_open"


def is_infrastructure_failure(output: ToolOutput) -> bool:
    """True when the tool, not the request, is what failed."""
    if output.success or output.model_feedback:
        return False
    # The class table decides; an unnamed code counts as an outage.
    return classify(output.error_code) is ErrorClass.INFRA


def outcome_of_failure(output: ToolOutput) -> Outcome:
    """How a tool's failure counts in the tool loop."""
    error_class = classify(output.error_code)
    # Denials stop the loop at once: asking again cannot change who the user is.
    if error_class is ErrorClass.DENIED:
        return "denied"
    if error_class is ErrorClass.EXHAUSTED:
        return "exhausted"
    # An outage first: some transports flag themselves repairable for the fixed
    # route's retry, but no rewording by the model can bring a service back.
    if is_infrastructure_failure(output):
        return "unavailable"
    if output.repairable or output.model_feedback:
        return "repairable"
    return "unavailable"


class BreakerStore(Protocol):
    def incr(self, key: str) -> int: ...
    def expire(self, key: str, seconds: int) -> object: ...
    def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None
    ) -> object: ...
    def exists(self, key: str) -> int: ...
    def delete(self, *keys: str) -> object: ...


class CircuitBreaker:
    """Open after repeated failures, then let one call test whether it recovered.

    State lives in a shared store because workers are separate processes.  If the
    store itself fails the breaker allows the call: it protects the tool, it is
    not a security control.
    """

    def __init__(
        self,
        key: str,
        store: BreakerStore,
        *,
        threshold: int = 5,
        window_seconds: int = 60,
        cooldown_seconds: int = 30,
        probe_seconds: int = 30,
    ) -> None:
        self._key = f"tool-circuit:{key}"
        self._store = store
        self._threshold = threshold
        self._window = window_seconds
        self._cooldown = cooldown_seconds
        self._probe_seconds = probe_seconds

    def _safely(self, action: Callable[[], object], fallback: object) -> object:
        try:
            return action()
        except SoftTimeLimitExceeded:
            raise  # the task is out of time, not this step
        except Exception:
            logger.warning("Circuit breaker store unavailable", exc_info=True)
            return fallback

    def before_call(self) -> Literal["closed", "probe", "open"]:
        def decide() -> str:
            if self._store.exists(f"{self._key}:open"):
                return "open"
            if not self._store.exists(f"{self._key}:tripped"):
                return "closed"
            acquired = self._store.set(
                f"{self._key}:probe", "1", nx=True, ex=self._probe_seconds
            )
            return "probe" if acquired else "open"

        return self._safely(decide, "closed")  # type: ignore[return-value]

    def is_open(self) -> bool:
        """Cooling down now; unlike before_call it never takes the probe."""
        return bool(
            self._safely(lambda: self._store.exists(f"{self._key}:open"), False)
        )

    def record_success(self) -> None:
        self._safely(
            lambda: self._store.delete(
                f"{self._key}:failures",
                f"{self._key}:tripped",
                f"{self._key}:probe",
            ),
            None,
        )

    def record_failure(self) -> None:
        def record() -> None:
            failures_key = f"{self._key}:failures"
            failures = self._store.incr(failures_key)
            if failures == 1:
                self._store.expire(failures_key, self._window)
            tripped = self._store.exists(f"{self._key}:tripped")
            if failures >= self._threshold or tripped:
                self._store.set(f"{self._key}:open", "1", ex=self._cooldown)
                self._store.set(f"{self._key}:tripped", "1")
                self._store.delete(f"{self._key}:probe")
                logger.warning("Tool circuit opened", extra={"circuit": self._key})

        self._safely(record, None)


def record_outcome(
    service: CircuitBreaker | None, dependency: CircuitBreaker, output: ToolOutput
) -> None:
    """T6: tell each breaker what one executed attempt says about it.

    service is the agent-tools service's breaker (None for an in-process tool);
    dependency is the tool's own breaker, e.g. one company's business database.
    - mcp_transport_unavailable: the service was not reached -> service failure;
      it says nothing about the database, so dependency is left alone;
    - any other infrastructure failure: the service answered (service success),
      what it depends on did not -> dependency failure;
    - anything else (success, a bad request, a denial): both answered -> success.
    """
    if output.error_code == "mcp_transport_unavailable":
        if service is not None:
            service.record_failure()
        return
    if service is not None:
        service.record_success()
    if is_infrastructure_failure(output):
        dependency.record_failure()
    else:
        dependency.record_success()


class FallbackTool(Tool):
    """Switch to a tool of the same kind when the first one is out of service."""

    def __init__(self, primary: Tool, secondary: Tool) -> None:
        self._primary = primary
        self._secondary = secondary

    @property
    def name(self) -> str:
        return self._primary.name

    @property
    def description(self) -> str:
        return self._primary.description

    def execute(self, input: ToolInput) -> ToolOutput:
        output = self._primary.execute(input)
        if output.error_code != CIRCUIT_OPEN_CODE and not is_infrastructure_failure(
            output
        ):
            return output
        logger.warning(
            "Tool switched", extra={"tool": self.name, "from": output.error_code}
        )
        switched = self._secondary.execute(input)
        if switched.success and isinstance(switched.data, dict):
            switched.data = {**switched.data, "switched_from": output.error_code}
        return switched


def redis_breaker_store() -> BreakerStore:
    import redis
    from app.core.settings import get_settings

    # redis-py's stubs type replies loosely; the client satisfies BreakerStore.
    return cast(
        BreakerStore,
        redis.Redis.from_url(
            get_settings().redis_url,
            socket_timeout=0.2,
            socket_connect_timeout=0.2,
        ),
    )


class InMemoryBreakerStore:
    """Thread-safe shared in-memory BreakerStore for single-process & offline tests."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._values: dict[str, str | int] = {}
        self._expiry: dict[str, float] = {}

    def _alive(self, key: str) -> bool:
        exp = self._expiry.get(key)
        if exp is not None and exp <= self._clock():
            self._values.pop(key, None)
            self._expiry.pop(key, None)
            return False
        return key in self._values

    def incr(self, key: str) -> int:
        with self._lock:
            current = int(self._values[key]) if self._alive(key) else 0
            nxt = current + 1
            self._values[key] = nxt
            return nxt

    def expire(self, key: str, seconds: int) -> bool:
        with self._lock:
            if key not in self._values:
                return False
            self._expiry[key] = self._clock() + max(0, seconds)
            return True

    def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None
    ) -> bool | None:
        with self._lock:
            if nx and self._alive(key):
                return None
            self._values[key] = value
            self._expiry.pop(key, None)
            if ex is not None:
                self._expiry[key] = self._clock() + max(0, ex)
            return True

    def exists(self, key: str) -> int:
        with self._lock:
            return int(self._alive(key))

    def delete(self, *keys: str) -> int:
        with self._lock:
            removed = 0
            for key in keys:
                if key in self._values:
                    removed += 1
                self._values.pop(key, None)
                self._expiry.pop(key, None)
            return removed

    def clear(self) -> None:
        with self._lock:
            self._values.clear()
            self._expiry.clear()


class InvocationFence:
    """Tracks timed-out/voided tool invocations so late responses are strictly discarded."""

    def __init__(self, *, max_entries: int = 4096) -> None:
        self._max_entries = max(16, max_entries)
        self._lock = threading.Lock()
        self._voided: OrderedDict[str, str] = OrderedDict()
        self._discarded_count = 0

    def mark_void(self, invocation_id: str, *, reason: str = "timeout") -> None:
        with self._lock:
            self._voided[invocation_id] = reason
            self._voided.move_to_end(invocation_id)
            while len(self._voided) > self._max_entries:
                self._voided.popitem(last=False)

    def is_void(self, invocation_id: str) -> bool:
        with self._lock:
            return invocation_id in self._voided

    def accept_or_discard(self, invocation_id: str, result: _T) -> _T | None:
        with self._lock:
            if invocation_id in self._voided:
                self._discarded_count += 1
                reason = self._voided[invocation_id]
                logger.warning(
                    "Late tool result discarded",
                    extra={"invocation_id": invocation_id, "reason": reason},
                )
                return None
            return result

    @property
    def discarded_count(self) -> int:
        with self._lock:
            return self._discarded_count

    @property
    def voided_count(self) -> int:
        with self._lock:
            return len(self._voided)

    def clear(self) -> None:
        with self._lock:
            self._voided.clear()
            self._discarded_count = 0


class ToolCallTimeoutError(TimeoutError):
    """Raised when a tool call exceeds its deadline and its invocation is voided."""

    def __init__(self, invocation_id: str, timeout_seconds: float) -> None:
        super().__init__(
            redact_tool_error(
                f"tool invocation {invocation_id} timed out after {timeout_seconds:.2f}s"
            )
        )
        self.invocation_id = invocation_id
        self.timeout_seconds = timeout_seconds


_SHARED_BREAKER_STORE = InMemoryBreakerStore()
_SHARED_INVOCATION_FENCE = InvocationFence()
_STEP_DEADLINE_SCOPE: ContextVar[tuple[float, Callable[[], float]] | None] = ContextVar(
    "tool_step_deadline_scope", default=None
)
_TIMEOUT_EXECUTOR = ThreadPoolExecutor(
    max_workers=16, thread_name_prefix="tool-timeout"
)


@contextmanager
def step_deadline_scope(
    deadline: float, *, clock: Callable[[], float] = time.monotonic
) -> Iterator[None]:
    """Bind the active loop step's monotonic deadline and clock for nested ToolRuntime calls."""
    token = _STEP_DEADLINE_SCOPE.set((deadline, clock))
    try:
        yield
    finally:
        _STEP_DEADLINE_SCOPE.reset(token)


def current_step_deadline() -> tuple[float, Callable[[], float]] | None:
    """Return the active (deadline, clock) bound by step_deadline_scope, if any."""
    return _STEP_DEADLINE_SCOPE.get()


def shared_breaker_store() -> InMemoryBreakerStore:
    """Shared in-memory breaker store across tasks in the current process."""
    return _SHARED_BREAKER_STORE


def shared_invocation_fence() -> InvocationFence:
    """Shared invocation fence for discarding late tool responses."""
    return _SHARED_INVOCATION_FENCE


def reset_shared_tool_resilience() -> None:
    """Test hook: clear shared in-memory breakers and voided invocation fence."""
    _SHARED_BREAKER_STORE.clear()
    _SHARED_INVOCATION_FENCE.clear()


def run_with_timeout(
    fn: Callable[[], _T],
    *,
    timeout_seconds: float,
    invocation_id: str,
    fence: InvocationFence | None = None,
) -> _T:
    """Run ``fn`` under a hard deadline; void ``invocation_id`` and discard late output."""
    active_fence = fence if fence is not None else _SHARED_INVOCATION_FENCE
    future = _TIMEOUT_EXECUTOR.submit(fn)
    try:
        value = future.result(timeout=max(0.001, float(timeout_seconds)))
    except SoftTimeLimitExceeded:
        active_fence.mark_void(invocation_id, reason="soft_time_limit")
        raise
    except FuturesTimeoutError as exc:
        active_fence.mark_void(invocation_id, reason="timeout")
        future.cancel()

        def _discard_late(done_future) -> None:
            if not done_future.cancelled():
                _ = done_future.exception()
            active_fence.accept_or_discard(invocation_id, None)

        future.add_done_callback(_discard_late)
        raise ToolCallTimeoutError(invocation_id, timeout_seconds) from exc

    accepted = active_fence.accept_or_discard(invocation_id, value)
    if accepted is None and active_fence.is_void(invocation_id):
        raise ToolCallTimeoutError(invocation_id, timeout_seconds)
    return value
