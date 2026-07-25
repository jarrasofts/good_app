"""Correlation-ID middleware.

Every request gets an id that appears in:

* the `X-Request-Id` response header (so a user can quote it in a ticket),
* every log line emitted while handling the request (via `structlog.contextvars`),
* the error body of any 4xx/5xx we generate,
* the Celery task payload for work the request enqueues.

That single id is what lets you reconstruct one user's journey across the API,
the worker and the database from three different log streams.

Inbound ids are *accepted but validated*: an upstream gateway or the frontend may
already have generated one, and honouring it keeps the trace whole. Because the
value ends up in a response header, it is length-limited and stripped of anything
that could smuggle a CRLF (header injection) or blow up a log parser.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

from app.core.logging import bind_request_context, clear_request_context, get_logger

logger = get_logger("app.access")

REQUEST_ID_HEADER = "X-Request-Id"
CORRELATION_ID_HEADER = "X-Correlation-Id"
MAX_REQUEST_ID_LENGTH = 64

# Printable ASCII minus the characters that matter in a header value. Anything
# outside this set means we mint a fresh id instead of echoing attacker input.
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._\-]{8,64}$")

# Probes are scraped several times a second; access-logging them buries the
# signal and costs real money at ingest.
_SILENT_PATHS = frozenset({"/health", "/health/live", "/health/ready", "/metrics"})


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Attach a correlation id to the request, the logs and the response."""

    def __init__(self, app: ASGIApp, *, header_name: str = REQUEST_ID_HEADER) -> None:
        super().__init__(app)
        self._header_name = header_name

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = self._resolve_request_id(request)

        # `request.state` makes the id available to endpoints and exception
        # handlers, which run outside the structlog context in some code paths.
        request.state.request_id = request_id

        # Bind *before* anything else runs so even a middleware failure below is
        # logged with the id attached.
        clear_request_context()
        bind_request_context(
            request_id=request_id,
            http_method=request.method,
            http_path=request.url.path,
            client_ip=request.client.host if request.client else None,
        )

        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            duration_ms = (time.perf_counter() - started) * 1000
            logger.exception("request_failed", duration_ms=round(duration_ms, 2))
            # contextvars leak across tasks if we do not clear them, and a stale
            # request_id on an unrelated background task is worse than none.
            clear_request_context()
            # Re-raise: turning exceptions into responses is the exception
            # handlers' job, not the logger's. The handler reads the id back
            # from `request.state`, which survives this unwinding.
            raise

        duration_ms = (time.perf_counter() - started) * 1000
        response.headers[self._header_name] = request_id
        # Some gateways normalise to `X-Correlation-Id`; emitting both costs
        # nothing and saves an afternoon of confusion.
        response.headers.setdefault(CORRELATION_ID_HEADER, request_id)
        # Cheap server-side timing that survives even when tracing is disabled.
        response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"

        if request.url.path not in _SILENT_PATHS:
            logger.info(
                "request_completed",
                status_code=response.status_code,
                duration_ms=round(duration_ms, 2),
            )

        clear_request_context()
        return response

    @staticmethod
    def _resolve_request_id(request: Request) -> str:
        """Reuse a trusted inbound id, otherwise mint a UUID4."""
        for header in (REQUEST_ID_HEADER, CORRELATION_ID_HEADER):
            candidate = request.headers.get(header)
            if candidate and len(candidate) <= MAX_REQUEST_ID_LENGTH:
                sanitized = candidate.strip()
                if _SAFE_REQUEST_ID.fullmatch(sanitized):
                    return sanitized
        return str(uuid.uuid4())
