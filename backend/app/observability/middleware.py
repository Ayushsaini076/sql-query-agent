"""ASGI middleware: request id, HTTP metrics and request log lines.

Written as plain ASGI (not BaseHTTPMiddleware) so streamed SSE responses pass through
unbuffered and the request's ContextVars stay visible to the route handler.
"""

from __future__ import annotations

import logging
import time

from opentelemetry import trace
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.observability.context import REQUEST_ID_HEADER, reset_request_id, resolve_request_id, set_request_id
from app.observability.metrics import HTTP_DURATION, HTTP_REQUESTS

logger = logging.getLogger("sql_agent")
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}


class RequestObservabilityMiddleware:
    def __init__(self, app: ASGIApp, *, excluded_paths: frozenset[str] = frozenset({"/metrics"})):
        self.app = app
        self.excluded_paths = excluded_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self.excluded_paths:
            await self.app(scope, receive, send)
            return

        request_id = resolve_request_id(Headers(scope=scope).get(REQUEST_ID_HEADER))
        token = set_request_id(request_id)
        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("http.request_id", request_id)
        method = scope["method"] if scope["method"] in _METHODS else "OTHER"
        status_code = 500  # if the app raises before responding, the server answers 500
        start = time.perf_counter()
        logger.info("http_request_started", extra={"method": method, "path": scope["path"]})

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            elapsed = time.perf_counter() - start
            route = _route_template(scope)
            HTTP_REQUESTS.labels(method, route, str(status_code)).inc()
            HTTP_DURATION.labels(method, route).observe(elapsed)
            level = logging.ERROR if status_code >= 500 else logging.WARNING if status_code >= 400 else logging.INFO
            logger.log(level, "http_request_completed", extra={
                "method": method, "route": route, "status_code": status_code,
                "duration_ms": round(elapsed * 1000, 1),
            })
            reset_request_id(token)


def _route_template(scope: Scope) -> str:
    """The matched route's path template (e.g. /api/sessions/{session_id}), never the raw path."""
    route = scope.get("route")
    return getattr(route, "path", None) or "unmatched"
