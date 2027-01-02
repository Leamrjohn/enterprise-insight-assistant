import logging
import re
import time
from uuid import uuid4

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.core import tracing
from app.core.logging import request_id_context
from app.core.rate_limit import (
    LOGIN_FAILURE_WINDOW_SECONDS,
    LOGIN_MAX_FAILURES,
    check_request_rate_limit,
    extract_client_ip,
    refund_login_failure_slot,
    reserve_login_failure_slot,
)
from app.core.settings import get_settings
from app.modules.observability.rejection_audit import record_analysis_request_rejection

logger = logging.getLogger("app.request")

HEALTH_PATHS = {"/health", "/health/live", "/health/ready"}
# Both check a password, so they share one count: 401 and 409 are their wrong answers.
PASSWORD_PATHS = {"/auth/login", "/auth/membership-applications/reapply"}
PASSWORD_FAILURE_STATUSES = {401, 409}
_CONVERSATION_MESSAGE_PATH = re.compile(r"^/conversations/\d+/messages$")
_AUDITED_REJECTION_STATUSES = {403, 404, 409, 422, 429}

__all__ = [
    "HEALTH_PATHS",
    "LOGIN_FAILURE_WINDOW_SECONDS",
    "LOGIN_MAX_FAILURES",
    "PASSWORD_FAILURE_STATUSES",
    "PASSWORD_PATHS",
    "request_context_middleware",
]


def _is_audited_analysis_rejection(request: Request, response: Response) -> bool:
    return (
        request.method == "POST"
        and _CONVERSATION_MESSAGE_PATH.fullmatch(request.url.path) is not None
        and response.status_code in _AUDITED_REJECTION_STATUSES
        and isinstance(getattr(request.state, "company_id", None), int)
    )


def _rate_limited(*, retry_after: int, request_id: str) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={
            "code": "rate_limited",
            "message": "请求过于频繁，请稍后重试。",
            "details": [],
        },
        headers={
            "Retry-After": str(retry_after),
            "X-Request-ID": request_id,
        },
    )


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

    try:
        # ── 限流检查 ──────────────────────────────
        if request.method != "OPTIONS" and request.url.path not in HEALTH_PATHS:
            decision = await run_in_threadpool(check_request_rate_limit, request)
            if not decision.allowed:
                return _rate_limited(
                    retry_after=decision.retry_after, request_id=request_id
                )

        # Refuse before the handler, so blocked guesses never reach password hashing.
        # Count the attempt up front and refund it unless it fails: checking only after
        # the response let parallel guesses all pass the check.
        login_window_key: str | None = None
        if _checks_password(request):
            login_ip = extract_client_ip(request, get_settings().trusted_proxy_cidrs)
            login_decision = await run_in_threadpool(
                reserve_login_failure_slot, login_ip
            )
            if not login_decision.allowed:
                return _rate_limited(
                    retry_after=login_decision.retry_after, request_id=request_id
                )
            login_window_key = login_decision.window_key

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
                login_window_key is not None
                and response.status_code not in PASSWORD_FAILURE_STATUSES
            ):
                await run_in_threadpool(refund_login_failure_slot, login_window_key)
            if _is_audited_analysis_rejection(request, response):
                await run_in_threadpool(
                    record_analysis_request_rejection,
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
