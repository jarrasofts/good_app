"""OpenTelemetry wiring.

We use *auto-instrumentation* libraries rather than hand-rolled spans because
the interesting spans in this application are all at integration boundaries
(HTTP in, SQL out, Redis out, Celery publish/consume) and those libraries
already produce spans with the correct semantic-convention attributes.

Everything here is optional and guarded:

* `OTEL_ENABLED=false` (the default) makes this module a no-op, so a developer
  who has not started a collector does not see export errors every 5 seconds.
* Each instrumentation import is individually try/except'd -- a missing optional
  package must never stop the API from serving traffic.

Export path: OTLP/HTTP to a collector (`otel-collector:4318`), which then fans
out to Tempo/Jaeger. Choosing HTTP over gRPC keeps the dependency tree free of
`grpcio`, which has a habit of breaking wheels on new Python releases.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.core.config import Settings
from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine

logger = get_logger(__name__)

# Health and metrics endpoints are scraped every few seconds by kubelet and
# Prometheus. Tracing them buries the real traffic in noise and costs money.
_EXCLUDED_URLS = "health,healthz,livez,readyz,metrics"

_tracer_provider: Any = None


def setup_telemetry(app: FastAPI, engine: AsyncEngine, settings: Settings) -> None:
    """Install tracing for FastAPI, SQLAlchemy, asyncpg and Redis."""
    global _tracer_provider

    if not settings.otel_enabled:
        logger.info("telemetry_disabled", reason="OTEL_ENABLED=false")
        return

    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
    except ImportError:  # pragma: no cover - optional dependency
        logger.warning("telemetry_sdk_missing", hint="pip install opentelemetry-sdk")
        return

    resource = Resource.create(
        {
            "service.name": settings.otel_service_name,
            "service.version": settings.app_version,
            "deployment.environment": settings.environment,
        }
    )

    # ParentBased(TraceIdRatioBased) keeps traces *whole*: once the edge decides
    # to sample a trace, every downstream service honours that decision instead
    # of independently re-rolling the dice and producing broken traces.
    provider = TracerProvider(
        resource=resource,
        sampler=ParentBased(root=TraceIdRatioBased(settings.otel_traces_sampler_ratio)),
    )

    if settings.otel_console_export:
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))

    if settings.otel_exporter_otlp_endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            provider.add_span_processor(
                # Batching is essential: a span-per-request synchronous export
                # would add network latency to every user request.
                BatchSpanProcessor(
                    OTLPSpanExporter(
                        endpoint=f"{settings.otel_exporter_otlp_endpoint.rstrip('/')}/v1/traces",
                        timeout=5,
                    ),
                    max_queue_size=2048,
                    schedule_delay_millis=5000,
                    max_export_batch_size=512,
                )
            )
        except ImportError:  # pragma: no cover
            logger.warning("otlp_exporter_missing")

    trace.set_tracer_provider(provider)
    _tracer_provider = provider

    _instrument_fastapi(app, provider)
    _instrument_sqlalchemy(engine, provider)
    _instrument_asyncpg(provider)
    _instrument_redis(provider)
    _instrument_logging(provider)

    logger.info(
        "telemetry_enabled",
        endpoint=settings.otel_exporter_otlp_endpoint,
        sample_ratio=settings.otel_traces_sampler_ratio,
    )


def _instrument_fastapi(app: FastAPI, provider: Any) -> None:
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(
            app, tracer_provider=provider, excluded_urls=_EXCLUDED_URLS
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("fastapi_instrumentation_failed", error=str(exc))


def _instrument_sqlalchemy(engine: AsyncEngine, provider: Any) -> None:
    try:
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        # The instrumentation hooks SQLAlchemy *Core* events, which live on the
        # underlying sync engine even when we drive it asynchronously.
        SQLAlchemyInstrumentor().instrument(
            engine=engine.sync_engine,
            tracer_provider=provider,
            enable_commenter=True,  # adds the trace id as a SQL comment
        )
    except Exception as exc:  # pragma: no cover
        logger.warning("sqlalchemy_instrumentation_failed", error=str(exc))


def _instrument_asyncpg(provider: Any) -> None:
    try:
        from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor

        AsyncPGInstrumentor().instrument(tracer_provider=provider)
    except Exception as exc:  # pragma: no cover
        logger.debug("asyncpg_instrumentation_skipped", error=str(exc))


def _instrument_redis(provider: Any) -> None:
    try:
        from opentelemetry.instrumentation.redis import RedisInstrumentor

        RedisInstrumentor().instrument(tracer_provider=provider)
    except Exception as exc:  # pragma: no cover
        logger.warning("redis_instrumentation_failed", error=str(exc))


def _instrument_logging(provider: Any) -> None:
    try:
        from opentelemetry.instrumentation.logging import LoggingInstrumentor

        # `set_logging_format=False`: our structlog processor already injects
        # trace_id/span_id, and letting OTel rewrite the format string would
        # undo the JSON rendering.
        LoggingInstrumentor().instrument(tracer_provider=provider, set_logging_format=False)
    except Exception as exc:  # pragma: no cover
        logger.debug("logging_instrumentation_skipped", error=str(exc))


def shutdown_telemetry() -> None:
    """Flush pending spans on shutdown.

    Without this, the last few seconds of traces before a pod terminates are
    dropped -- exactly the traces you want when debugging a crash-loop.
    """
    global _tracer_provider
    if _tracer_provider is None:
        return
    try:
        _tracer_provider.shutdown()
    except Exception as exc:  # pragma: no cover
        logger.warning("telemetry_shutdown_failed", error=str(exc))
    finally:
        _tracer_provider = None
