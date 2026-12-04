"""FastAPI application factory.

`create_app()` is a factory rather than a module-level singleton so that:

* tests can build an isolated app per test module with overridden dependencies,
* configuration is read once, at construction, and passed down explicitly,
* nothing connects to a database or a broker at *import* time.

The module still exposes `app = create_app()` at the bottom because that is what
`uvicorn app.main:app` needs.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.router import api_router, health_router, redirect_router
from app.core.celery_app import celery_app, configure_celery_app
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.core.telemetry import setup_telemetry, shutdown_telemetry
from app.db.redis import check_redis_health, close_redis, get_redis_client
from app.db.session import check_database_health, dispose_engine, get_engine
from app.middleware.correlation_id import CorrelationIdMiddleware
from app.middleware.rate_limiter import RateLimiterMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.services.link_service import LinkServiceError

logger = get_logger(__name__)

DESCRIPTION = """
A production-grade URL shortener with asynchronous click analytics.

* `POST /api/links` -- create a short link (optionally with a custom alias)
* `GET /{short_code}` -- 301 redirect to the destination
* `GET /api/analytics` -- top links by clicks (requires the `X-API-Key` header)
"""


def _lifespan_factory(settings: Settings) -> Any:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Start-up and shut-down.

        Start-up work is limited to things that must succeed *before* the pod is
        marked ready. We deliberately do **not** hard-fail on a dependency being
        down: the readiness probe already handles that, and crash-looping on a
        transient database blip turns a 30-second outage into a much longer one.
        """
        configure_logging(settings)
        logger.info(
            "application_starting",
            environment=settings.environment,
            version=settings.app_version,
            base_url=settings.public_base_url,
        )

        # NOTE: telemetry is set up in `create_app`, NOT here. Instrumenting
        # FastAPI installs ASGI middleware, and Starlette refuses to accept
        # middleware once startup has begun -- which is exactly where a lifespan
        # runs. See the comment at the call site.
        #
        # Re-apply settings in case the module-level Celery app was built before
        # the environment was fully populated (the test-suite does exactly this).
        configure_celery_app(celery_app, settings)

        # Warm the connection pools concurrently so the first real request does
        # not pay for TCP + TLS + auth handshakes.
        db_ok, redis_ok = await asyncio.gather(
            check_database_health(), check_redis_health(), return_exceptions=False
        )
        logger.info("dependency_warmup_complete", postgres=db_ok, redis=redis_ok)

        try:
            yield
        finally:
            logger.info("application_stopping")
            # Order matters: stop exporting spans last so shutdown itself is
            # traced, and close the pools before the loop goes away.
            await close_redis()
            await dispose_engine()
            shutdown_telemetry()
            logger.info("application_stopped")

    return lifespan


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a fully configured FastAPI application."""
    settings = settings or get_settings()
    configure_logging(settings)

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=DESCRIPTION,
        lifespan=_lifespan_factory(settings),
        # Interactive docs are an information-disclosure surface (they enumerate
        # every endpoint and schema). Off in production; the OpenAPI JSON is
        # still generated for the CI contract check.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None if settings.is_production else "/redoc",
        openapi_url="/openapi.json" if not settings.is_production else None,
        # 307/308 preserve the method; leaving redirect_slashes on would make
        # `/api/links/` a 307 to `/api/links`, an easy source of client confusion.
        redirect_slashes=False,
        contact={"name": "Platform Engineering", "email": "platform@example.com"},
        license_info={"name": "MIT"},
    )

    _register_middleware(app, settings)
    _register_exception_handlers(app)
    # ORDER IS LOAD-BEARING: `_register_metrics` adds the `/metrics` route, and
    # `_register_routers` adds the `/{short_code}` catch-all. Starlette matches
    # in registration order, so metrics MUST come first -- otherwise "metrics"
    # is a valid short code shape and every scrape is handled by the redirect
    # endpoint (a 404 plus a pointless database lookup, several times a second).
    _register_metrics(app, settings)
    _register_routers(app)

    # MUST happen during construction, not in the lifespan.
    #
    # Instrumenting FastAPI installs an ASGI middleware, and Starlette raises
    # "Cannot add middleware after an application has started" once startup is
    # under way -- which is precisely when a lifespan function runs. Calling this
    # from the lifespan therefore failed on every boot, and because the
    # instrumentation helper logs the failure and carries on, the only evidence
    # was one warning line in the startup logs.
    #
    # The visible symptom was subtle enough to survive review: traces still
    # appeared in Jaeger, because the Redis and SQLAlchemy instrumentations are
    # not middleware and installed fine. But every span was a bare client call
    # with no parent, so there was no `POST /api/links` to open and no way to see
    # which database queries belonged to which request -- the entire point of
    # distributed tracing.
    #
    # Added last so the tracing middleware is outermost (Starlette applies
    # middleware in reverse), which makes the server span enclose every other
    # middleware rather than starting after them.
    setup_telemetry(app, get_engine(), settings)

    return app


# --------------------------------------------------------------------------- #
# Middleware
# --------------------------------------------------------------------------- #
def _register_middleware(app: FastAPI, settings: Settings) -> None:
    """Install middleware.

    Starlette applies `add_middleware` in reverse: **the last one added is the
    outermost**. The desired execution order, outermost first, is

        CorrelationId -> SecurityHeaders -> CORS -> RateLimiter -> router

    so we add them bottom-up. Getting this wrong is subtle and expensive: put
    CORS inside the rate limiter and a throttled browser client sees an opaque
    CORS error instead of a 429.
    """
    # 4. Innermost: reject abusive traffic before it reaches any handler.
    app.add_middleware(
        RateLimiterMiddleware,
        settings=settings,
        # A factory, not a client: the Redis pool is created lazily on first use,
        # which may be after the middleware stack is built.
        redis_factory=get_redis_client,
    )

    # 3. CORS. An explicit origin allowlist -- never `*`, which combined with
    #    credentials is rejected by browsers anyway and is a real leak without.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=settings.cors_allow_credentials,
        # Only the methods and headers this API actually uses.
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-API-Key", "X-Request-Id", "Accept"],
        expose_headers=[
            "X-Request-Id",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
            "Retry-After",
            "Location",
        ],
        max_age=600,
    )

    # 2. Security headers on every response, including errors produced above.
    app.add_middleware(SecurityHeadersMiddleware, settings=settings)

    # 1. Outermost: correlation id must be bound before anything can log.
    app.add_middleware(CorrelationIdMiddleware)


# --------------------------------------------------------------------------- #
# Exception handling
# --------------------------------------------------------------------------- #
def _register_exception_handlers(app: FastAPI) -> None:
    """One consistent error envelope for every failure mode.

    Shape: `{"detail": str, "code": str, "request_id": str|null, "errors": [...]}`
    The frontend renders `detail`, machines branch on `code`, and support quotes
    `request_id`.
    """

    @app.exception_handler(LinkServiceError)
    async def handle_domain_error(request: Request, exc: LinkServiceError) -> JSONResponse:
        # Domain errors carry their own HTTP status, which keeps the mapping
        # next to the business rule instead of duplicated in every endpoint.
        logger.info("domain_error", code=exc.code, detail=str(exc))
        return _error_response(request, exc.status_code, str(exc), exc.code)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = [
            {
                # `loc` starts with "body"/"query"; drop it so clients see the
                # field name they actually sent.
                "field": ".".join(str(part) for part in error["loc"][1:]) or "body",
                "message": error["msg"],
                "type": error["type"],
            }
            for error in exc.errors()
        ]
        logger.info("request_validation_failed", errors=errors)
        return _error_response(
            request,
            # The literal, not `status.HTTP_422_UNPROCESSABLE_ENTITY`: recent
            # Starlette releases renamed that constant and deprecated the old
            # name, and a deprecation warning on every validation failure is a
            # lot of noise for no benefit.
            422,
            "Request validation failed.",
            "validation_error",
            errors=errors,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {
            401: "unauthorized",
            403: "forbidden",
            404: "not_found",
            405: "method_not_allowed",
            429: "rate_limit_exceeded",
        }.get(exc.status_code, "http_error")
        response = _error_response(request, exc.status_code, str(exc.detail), code)
        # Preserve auth challenge / Retry-After headers set by the raiser.
        for key, value in (exc.headers or {}).items():
            response.headers[key] = value
        return response

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        # Log the full traceback server-side; return an opaque message to the
        # client. Stack traces in an HTTP response are an information leak that
        # tells an attacker your framework versions and file layout.
        logger.exception("unhandled_error", error_type=type(exc).__name__)
        return _error_response(
            request,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "An internal error occurred. Quote the request id when reporting this.",
            "internal_error",
        )


def _error_response(
    request: Request,
    status_code: int,
    detail: str,
    code: str,
    errors: list[dict[str, Any]] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "detail": detail,
        "code": code,
        "request_id": getattr(request.state, "request_id", None),
    }
    if errors:
        body["errors"] = errors
    return JSONResponse(status_code=status_code, content=body)


# --------------------------------------------------------------------------- #
# Routes & metrics
# --------------------------------------------------------------------------- #
def _register_routers(app: FastAPI) -> None:
    app.include_router(health_router)
    app.include_router(api_router)
    # LAST. See `app.api.router` -- the catch-all must not shadow anything.
    app.include_router(redirect_router)


def _register_metrics(app: FastAPI, settings: Settings) -> None:
    """Expose Prometheus metrics on `/metrics`.

    Note on multiprocess mode: `prometheus_client` keeps counters in process
    memory, so N uvicorn workers would each report their own slice. We therefore
    run **one worker per pod** (see `WEB_CONCURRENCY`) and let Kubernetes scale
    horizontally, which also gives per-pod metrics for free.
    """
    if not settings.metrics_enabled:
        return

    from prometheus_fastapi_instrumentator import Instrumentator

    Instrumentator(
        should_group_status_codes=False,  # keep 401 distinct from 404
        # Only record requests that matched a *route template*. Without this,
        # every scanned short code becomes its own `handler` label value and the
        # time-series count explodes; with it they all collapse to
        # `/{short_code}`, and unmatched 404s are dropped entirely.
        should_ignore_untemplated=True,
        should_instrument_requests_inprogress=True,
        excluded_handlers=["/metrics", "/health.*"],
        inprogress_labels=True,
    ).instrument(app).expose(
        app,
        endpoint="/metrics",
        include_in_schema=False,
        should_gzip=True,
    )


app = create_app()
"""ASGI entry point: `uvicorn app.main:app`."""


if __name__ == "__main__":  # pragma: no cover - convenience for `python -m app.main`
    import uvicorn

    _settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=_settings.host,
        port=_settings.port,
        reload=_settings.environment == "local",
        log_config=None,  # our structlog config owns logging
        access_log=False,  # replaced by CorrelationIdMiddleware's access log
    )
