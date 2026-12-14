import logging
import re
import time
from uuid import uuid4

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from app.core import tracing
from app.core.logging import request_id_context
from app.core.security import decode_access_token
from app.core.settings import get_settings
from app.modules.observability.rejection_audit import record_analysis_request_rejection

logger = logging.getLogger("app.request")

# ── 限流 ──────────────────────────────────
_rate_limit_store: dict[str, list[float]] = {}  # user or client host -> request times
# Separate store, so a flood of other requests cannot evict a blocked login source.
_login_failure_store: dict[str, list[float]] = {}  # client host -> failed logins
MAX_TRACKED_KEYS = 10_000
HEALTH_PATHS = {"/health", "/health/live", "/health/ready"}
# Both check a password, so they share one count: 401 and 409 are their wrong answers.
PASSWORD_PATHS = {"/auth/login", "/auth/membership-applications/reapply"}
PASSWORD_FAILURE_STATUSES = {401, 409}
# One open report page polls about 33 times a minute; several may be open.
SIGNED_IN_LIMIT_FACTOR = 3
LOGIN_MAX_FAILURES = 10
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
_CONVERSATION_MESSAGE_PATH = re.compile(r"^/conversations/\d+/messages$")
_AUDITED_REJECTION_STATUSES = {403, 404, 409, 422, 429}


def _is_audited_analysis_rejection(request: Request, response: Response) -> bool:
    return (
        request.method == "POST"
        and _CONVERSATION_MESSAGE_PATH.fullmatch(request.url.path) is not None
        and response.status_code in _AUDITED_REJECTION_STATUSES
        and isinstance(getattr(request.state, "company_id", None), int)
    )


def _rate_limited() -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={
            "code": "rate_limited",
            "message": "请求过于频繁，请稍后重试。",
            "details": [],
        },
    )


def _recent(store: dict[str, list[float]], key: str, window: float) -> list[float]:
    """Times for key inside the window; expired keys are dropped from the store."""
    cutoff = time.time() - window
    kept = [ts for ts in store.get(key, ()) if ts > cutoff]
    if kept:
        store[key] = kept
    else:
        store.pop(key, None)
    return kept


def _remember(store: dict[str, list[float]], key: str) -> None:
    if key not in store and len(store) >= MAX_TRACKED_KEYS:
        store.pop(next(iter(store)))  # oldest inserted key
    store.setdefault(key, []).append(time.time())


def _forget_one(store: dict[str, list[float]], key: str) -> None:
    times = store.get(key)
    if times:
        times.pop()
    if not times:
        store.pop(key, None)


def _client_host(request: Request) -> str:
    # Never X-Forwarded-For: any caller can set it.
    return request.client.host if request.client else "unknown"


def _check_rate_limit(request: Request) -> JSONResponse | None:
    """超过频率限制返回 429，未超限返回 None。

    A signed token counts per user.  Anything else, an API key included, counts
    per client host: a made-up credential must not open a fresh allowance.
    """
    if request.method == "OPTIONS" or request.url.path in HEALTH_PATHS:
        return None
    settings = get_settings()
    limit = settings.rate_limit_max_requests
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    claims = decode_access_token(token) if scheme.lower() == "bearer" else None
    if claims is not None:
        key = f"user:{claims[0]}"
        limit *= SIGNED_IN_LIMIT_FACTOR
    else:
        key = f"host:{_client_host(request)}"
    if (
        len(_recent(_rate_limit_store, key, settings.rate_limit_window_seconds))
        >= limit
    ):
        return _rate_limited()
    _remember(_rate_limit_store, key)
    return None


def _checks_password(request: Request) -> bool:
    return request.method == "POST" and request.url.path in PASSWORD_PATHS


async def request_context_middleware(
    request: Request,
    call_next,
) -> Response:
    incoming_request_id = request.headers.get("X-Request-ID", "")
    request_id = (
        incoming_request_id if 0 < len(incoming_request_id) <= 128 else uuid4().hex
    )
    token = request_id_context.set(request_id)
    request.state.request_id = request_id

    # ── 限流检查 ──────────────────────────────
    rate_limit_response = _check_rate_limit(request)
    if rate_limit_response is not None:
        return rate_limit_response
    # Refuse before the handler, so blocked guesses never reach password hashing.
    # Count the attempt up front and refund it unless it fails: checking only after
    # the response let parallel guesses all pass the check.
    login_host = _client_host(request) if _checks_password(request) else None
    if login_host is not None:
        if (
            len(_recent(_login_failure_store, login_host, LOGIN_FAILURE_WINDOW_SECONDS))
            >= LOGIN_MAX_FAILURES
        ):
            return _rate_limited()
        _remember(_login_failure_store, login_host)

    start_time = time.perf_counter()

    try:
        with tracing.span(
            "http.request",
            attributes={"http.request.method": request.method},
        ) as current:
            response = await call_next(request)
            route = getattr(request.scope.get("route"), "path", None)
            if route:
                # The route template, never the concrete path with ids.
                current.update_name(f"{request.method} {route}")
                tracing.set_attributes(current, {"http.route": route})
            tracing.set_attributes(
                current, {"http.response.status_code": response.status_code}
            )
    except Exception:
        duration_ms = round(
            (time.perf_counter() - start_time) * 1000,
            2,
        )
        logger.exception(
            "Unhandled request error",
            extra={
                "method": request.method,
                "path": request.url.path,
                "duration_ms": duration_ms,
            },
        )
        raise
    else:
        duration_ms = round(
            (time.perf_counter() - start_time) * 1000,
            2,
        )
        response.headers["X-Request-ID"] = request_id
        if (
            login_host is not None
            and response.status_code not in PASSWORD_FAILURE_STATUSES
        ):
            _forget_one(_login_failure_store, login_host)
        if _is_audited_analysis_rejection(request, response):
            record_analysis_request_rejection(
                company_id=request.state.company_id,
                request_id=request_id,
                operation="conversation_message",
                status_code=response.status_code,
            )
        logger.info(
            "Request completed",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        return response
    finally:
        request_id_context.reset(token)
