"""Redis fixed-window rate limiting with cooldown in-memory fallback."""

from __future__ import annotations

import ipaddress
import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from fastapi import Request
from redis import Redis
from redis.exceptions import RedisError

from app.core.security import decode_access_token
from app.core.settings import get_settings

logger = logging.getLogger("app.request")

READ_METHODS = frozenset({"GET", "HEAD"})
MAX_TRACKED_KEYS = 10_000
MAX_TRACKED_LOGIN_KEYS = 10_000
REDIS_FAILURE_COOLDOWN_SECONDS = 5.0
REDIS_SOCKET_TIMEOUT_SECONDS = 0.2
LOGIN_MAX_FAILURES = 10
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60

# Atomic fixed-window counter: never increments past limit and always sets TTL on new keys.
_CONSUME_LUA = """
local limit = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local current = tonumber(redis.call("GET", KEYS[1]) or "0")
if current >= limit then
    return {0, current}
end
current = redis.call("INCR", KEYS[1])
if current == 1 or redis.call("TTL", KEYS[1]) < 0 then
    redis.call("EXPIRE", KEYS[1], ttl)
end
return {1, current}
"""

_REFUND_LUA = """
local current = tonumber(redis.call("GET", KEYS[1]) or "0")
if current > 0 then
    return redis.call("DECR", KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    count: int
    retry_after: int
    window_key: str


class RateLimitBackend(Protocol):
    def consume(
        self, key: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision: ...

    def refund(self, window_key: str) -> None: ...


def _fixed_window_slot(
    key: str, *, window_seconds: int, now: float
) -> tuple[str, int, int]:
    window_id = int(now // window_seconds)
    window_end = (window_id + 1) * window_seconds
    retry_after = max(1, math.ceil(window_end - now))
    return f"{key}:{window_id}", retry_after, window_end


class InMemoryRateLimitBackend:
    """Bounded process-local fixed-window store used for tests and Redis cooldown."""

    def __init__(
        self,
        *,
        max_tracked_keys: int = MAX_TRACKED_KEYS,
        max_tracked_login_keys: int = MAX_TRACKED_LOGIN_KEYS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._max_tracked_keys = max_tracked_keys
        self._max_tracked_login_keys = max_tracked_login_keys
        self._clock = clock
        self._lock = threading.Lock()
        self._counts: dict[str, tuple[int, int]] = {}
        self._login_counts: dict[str, tuple[int, int]] = {}

    def _bucket_for(self, key: str) -> tuple[dict[str, tuple[int, int]], int]:
        if "rl:login-fail:" in key:
            return self._login_counts, self._max_tracked_login_keys
        return self._counts, self._max_tracked_keys

    def consume(
        self, key: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision:
        now = self._clock()
        window_key, retry_after, expires_at = _fixed_window_slot(
            key, window_seconds=window_seconds, now=now
        )
        with self._lock:
            store, max_keys = self._bucket_for(window_key)
            existing = store.get(window_key)
            count = 0 if existing is None or existing[1] <= now else existing[0]
            if count >= limit:
                return RateLimitDecision(
                    allowed=False,
                    count=count,
                    retry_after=retry_after,
                    window_key=window_key,
                )
            if window_key not in store and len(store) >= max_keys:
                expired = [tracked for tracked, (_, exp) in store.items() if exp <= now]
                for tracked in expired:
                    store.pop(tracked, None)
                while len(store) >= max_keys:
                    store.pop(next(iter(store)))
            new_count = count + 1
            store[window_key] = (new_count, expires_at)
            return RateLimitDecision(
                allowed=True,
                count=new_count,
                retry_after=retry_after,
                window_key=window_key,
            )

    def refund(self, window_key: str) -> None:
        with self._lock:
            store, _ = self._bucket_for(window_key)
            entry = store.get(window_key)
            if entry is None:
                return
            count, expires_at = entry
            if count <= 1:
                store.pop(window_key, None)
            else:
                store[window_key] = (count - 1, expires_at)

    def clear(self) -> None:
        with self._lock:
            self._counts.clear()
            self._login_counts.clear()

    def tracked_keys(self) -> list[str]:
        with self._lock:
            return [*self._counts.keys(), *self._login_counts.keys()]

    def __len__(self) -> int:
        with self._lock:
            return len(self._counts) + len(self._login_counts)


class RedisRateLimitBackend:
    """Shared Redis fixed-window limiter with cooldown fallback on outage."""

    def __init__(
        self,
        *,
        redis_url: str | None = None,
        client: Any | None = None,
        fallback: InMemoryRateLimitBackend | None = None,
        cooldown_seconds: float = REDIS_FAILURE_COOLDOWN_SECONDS,
        key_prefix: str = "",
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._redis_url = redis_url
        self._client = client
        self._owns_client = client is None
        self._fallback = fallback or InMemoryRateLimitBackend(clock=clock)
        self._cooldown_seconds = cooldown_seconds
        self._key_prefix = key_prefix
        self._clock = clock
        self._monotonic = monotonic
        self._state_lock = threading.Lock()
        self._cooldown_until = 0.0
        self._degraded = False

    def _get_client(self) -> Any:
        if self._client is None:
            url = self._redis_url or get_settings().redis_url
            self._client = Redis.from_url(
                url,
                socket_connect_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
                socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
            )
        return self._client

    def _in_cooldown(self, now_mono: float) -> bool:
        with self._state_lock:
            return now_mono < self._cooldown_until

    def _enter_cooldown(self, now_mono: float, exc: Exception) -> None:
        with self._state_lock:
            was_degraded = self._degraded
            self._degraded = True
            self._cooldown_until = now_mono + self._cooldown_seconds
        if not was_degraded:
            logger.warning(
                "Rate limiter Redis unavailable; cooling down for %.1fs and using "
                "in-memory fallback counters (%s)",
                self._cooldown_seconds,
                type(exc).__name__,
            )

    def _record_redis_success(self) -> None:
        with self._state_lock:
            was_degraded = self._degraded
            self._degraded = False
            self._cooldown_until = 0.0
        if was_degraded:
            self._fallback.clear()
            logger.warning(
                "Rate limiter Redis connection recovered; switching back from "
                "in-memory fallback (fallback window counters reset)"
            )

    def consume(
        self, key: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision:
        now = self._clock()
        prefixed_key = f"{self._key_prefix}{key}"
        window_key, retry_after, _ = _fixed_window_slot(
            prefixed_key, window_seconds=window_seconds, now=now
        )
        now_mono = self._monotonic()
        if self._in_cooldown(now_mono):
            return self._fallback.consume(
                prefixed_key, limit=limit, window_seconds=window_seconds
            )
        try:
            raw = self._get_client().eval(
                _CONSUME_LUA, 1, window_key, limit, window_seconds
            )
            allowed = bool(int(raw[0]))
            count = int(raw[1])
        except (RedisError, OSError) as exc:
            self._enter_cooldown(self._monotonic(), exc)
            return self._fallback.consume(
                prefixed_key, limit=limit, window_seconds=window_seconds
            )
        self._record_redis_success()
        return RateLimitDecision(
            allowed=allowed,
            count=count,
            retry_after=retry_after,
            window_key=window_key,
        )

    def refund(self, window_key: str) -> None:
        now_mono = self._monotonic()
        if self._in_cooldown(now_mono):
            self._fallback.refund(window_key)
            return
        try:
            self._get_client().eval(_REFUND_LUA, 1, window_key)
        except (RedisError, OSError) as exc:
            self._enter_cooldown(self._monotonic(), exc)
            self._fallback.refund(window_key)
            return
        self._record_redis_success()

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None


_backend_lock = threading.Lock()
_active_backend: RateLimitBackend | None = None


def get_rate_limit_backend() -> RateLimitBackend:
    global _active_backend
    with _backend_lock:
        if _active_backend is None:
            _active_backend = RedisRateLimitBackend()
        return _active_backend


def set_rate_limit_backend(
    backend: RateLimitBackend | None,
) -> RateLimitBackend | None:
    """Replace the process rate-limit backend (tests inject InMemoryRateLimitBackend)."""
    global _active_backend
    with _backend_lock:
        previous = _active_backend
        _active_backend = backend
        return previous


def _ip_in_cidrs(ip_text: str, cidrs: Sequence[str]) -> bool:
    try:
        address = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    return any(address in ipaddress.ip_network(cidr, strict=False) for cidr in cidrs)


def extract_client_ip(request: Request, trusted_proxy_cidrs: Sequence[str] = ()) -> str:
    """Return client IP; trust X-Forwarded-For only when peer is a trusted proxy."""
    peer_host = request.client.host if request.client else "unknown"
    if not trusted_proxy_cidrs or peer_host == "unknown":
        return peer_host
    if not _ip_in_cidrs(peer_host, trusted_proxy_cidrs):
        return peer_host
    forwarded_for = ",".join(request.headers.getlist("X-Forwarded-For"))
    if not forwarded_for:
        return peer_host
    # Walk right-to-left skipping trusted proxies so spoofed leftmost entries fail.
    hops = [part.strip() for part in forwarded_for.split(",") if part.strip()]
    for hop in reversed(hops):
        try:
            ipaddress.ip_address(hop)
        except ValueError:
            return peer_host
        if not _ip_in_cidrs(hop, trusted_proxy_cidrs):
            return hop
    return peer_host


def check_request_rate_limit(request: Request) -> RateLimitDecision:
    """Enforce read/write fixed-window limits by authenticated user or client IP."""
    settings = get_settings()
    bucket = "read" if request.method in READ_METHODS else "write"
    limit = (
        settings.rate_limit_read_max_requests
        if bucket == "read"
        else settings.rate_limit_max_requests
    )
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    claims = decode_access_token(token) if scheme.lower() == "bearer" else None
    if claims is not None:
        subject = f"user:{claims[0]}"
    else:
        subject = f"ip:{extract_client_ip(request, settings.trusted_proxy_cidrs)}"
    return get_rate_limit_backend().consume(
        f"rl:{bucket}:{subject}",
        limit=limit,
        window_seconds=settings.rate_limit_window_seconds,
    )


def reserve_login_failure_slot(client_ip: str) -> RateLimitDecision:
    """Reserve one failed-login slot up front so parallel guesses cannot slip past."""
    return get_rate_limit_backend().consume(
        f"rl:login-fail:ip:{client_ip}",
        limit=LOGIN_MAX_FAILURES,
        window_seconds=LOGIN_FAILURE_WINDOW_SECONDS,
    )


def refund_login_failure_slot(window_key: str) -> None:
    get_rate_limit_backend().refund(window_key)


def check_analysis_rate_limit(*, user_id: int, company_id: int) -> RateLimitDecision:
    """Enforce user-level and company-level buckets for analysis-initiating requests."""
    settings = get_settings()
    backend = get_rate_limit_backend()
    window_seconds = settings.rate_limit_window_seconds
    user_decision = backend.consume(
        f"rl:analysis:user:{user_id}",
        limit=settings.rate_limit_analysis_max_requests,
        window_seconds=window_seconds,
    )
    if not user_decision.allowed:
        return user_decision
    return backend.consume(
        f"rl:company:{company_id}:msg",
        limit=settings.rate_limit_company_analysis_max_requests,
        window_seconds=window_seconds,
    )
