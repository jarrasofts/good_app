"""Structured logging with `structlog`.

Design goals
------------
1. **One log format everywhere.** Application logs, uvicorn access logs, SQLAlchemy
   warnings and Celery output all flow through the same processor chain, so a
   log aggregator only needs one parser.
2. **Correlated.** Every line carries `request_id` (from the correlation-ID
   middleware) plus `trace_id`/`span_id` when a trace is active. That is what
   turns "logs" into "the story of one request".
3. **Machine readable in prod, human readable locally.** JSON for shipping,
   coloured key/value for `docker compose up`.

`structlog.contextvars` is the mechanism that makes correlation work with
asyncio: context variables are copied into each task, so a value bound at the
start of a request is visible in every coroutine that request spawns -- without
threading a logger object through every function signature.
"""

from __future__ import annotations

import logging
import logging.config
import sys
from collections.abc import MutableMapping
from typing import Any, cast

import structlog
from structlog.types import EventDict, Processor

from app.core.config import Settings

# Loggers whose default verbosity is unhelpful in production.
_NOISY_LOGGERS: dict[str, int] = {
    # uvicorn.access is replaced by our own middleware-driven access log, which
    # includes the request id. Leaving both on doubles the log volume.
    "uvicorn.access": logging.WARNING,
    "uvicorn.error": logging.INFO,
    "sqlalchemy.engine": logging.WARNING,
    "sqlalchemy.pool": logging.WARNING,
    "asyncio": logging.WARNING,
    "aiokafka": logging.WARNING,
    "celery.app.trace": logging.INFO,
    # The OTLP exporter logs a warning per failed export; at INFO it is a flood
    # whenever the collector restarts.
    "opentelemetry.exporter.otlp": logging.ERROR,
}


def add_open_telemetry_context(
    _logger: logging.Logger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """Inject the active trace/span id so logs join traces in Grafana/Tempo.

    Implemented defensively: OpenTelemetry is optional, and when no span is
    recording the ids are all-zero and therefore noise.
    """
    try:
        # Imported from the defining submodule rather than as
        # `from opentelemetry import trace` + `trace.get_current_span()`:
        # opentelemetry re-exports that name in a way mypy's strict
        # `no_implicit_reexport` rejects, reporting a valid call as
        # "module has no attribute".
        from opentelemetry.trace import get_current_span
    except ImportError:  # pragma: no cover - otel is an optional extra
        return event_dict

    span = get_current_span()
    context = span.get_span_context()
    if context.is_valid:
        # 32/16 hex chars is the W3C trace-context wire format that Tempo,
        # Jaeger and Datadog all understand.
        event_dict["trace_id"] = format(context.trace_id, "032x")
        event_dict["span_id"] = format(context.span_id, "016x")
    return event_dict


def drop_color_message_key(
    _logger: logging.Logger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """uvicorn duplicates the message under `color_message`; drop the duplicate."""
    event_dict.pop("color_message", None)
    return event_dict


def censor_sensitive_values(
    _logger: logging.Logger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """Redact anything that looks like a credential before it reaches disk.

    Defence in depth: developers add fields to log lines under time pressure,
    and a leaked API key in a log aggregator is a real incident. Cheap to run,
    and it only inspects top-level keys.
    """
    sensitive_markers = ("password", "secret", "token", "api_key", "authorization", "cookie")
    for key in list(event_dict.keys()):
        if any(marker in key.lower() for marker in sensitive_markers):
            event_dict[key] = "[REDACTED]"
    return event_dict


def _shared_processors(settings: Settings) -> list[Processor]:
    """Processors applied to *both* structlog and stdlib log records."""
    return [
        # Pull request_id / user-bound context from contextvars first so later
        # processors can see (and censor) it.
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        add_open_telemetry_context,
        drop_color_message_key,
        censor_sensitive_values,
        # Static fields that let you filter one service/version in Loki.
        _service_context(settings),
    ]


def _service_context(settings: Settings) -> Processor:
    def processor(_logger: logging.Logger, _method_name: str, event_dict: EventDict) -> EventDict:
        event_dict.setdefault("service", settings.app_name)
        event_dict.setdefault("version", settings.app_version)
        event_dict.setdefault("environment", settings.environment)
        return event_dict

    return processor


def configure_logging(settings: Settings) -> None:
    """Configure structlog + the stdlib logging bridge. Idempotent."""
    shared = _shared_processors(settings)

    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if settings.log_json
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )

    structlog.configure(
        processors=[
            *shared,
            # Hands the event dict to `ProcessorFormatter` below instead of
            # rendering it here -- that is what unifies structlog and stdlib.
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        # Caching is safe because we never reconfigure at runtime, and it makes
        # `get_logger()` essentially free on the hot path.
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        # `foreign_pre_chain` runs for records emitted by libraries that use
        # plain `logging` (uvicorn, SQLAlchemy, Celery ...), giving them the
        # same enrichment our own logs get.
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer,
        ],
    )

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    # Replace rather than append: uvicorn installs its own handlers, and
    # duplicates are the most common cause of double-logged lines.
    root.handlers = [handler]
    root.setLevel(settings.log_level)

    for name, level in _NOISY_LOGGERS.items():
        logger = logging.getLogger(name)
        logger.setLevel(max(level, logging.getLevelName(settings.log_level)))
        logger.handlers = []
        logger.propagate = True

    if settings.database_echo:
        logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO)

    # Never let an exception die silently in a background task.
    _install_unhandled_exception_hook()


def _install_unhandled_exception_hook() -> None:
    logger = structlog.get_logger("app.unhandled")

    def handle_exception(exc_type: type[BaseException], value: BaseException, tb: Any) -> None:
        if issubclass(exc_type, KeyboardInterrupt):  # pragma: no cover
            sys.__excepthook__(exc_type, value, tb)
            return
        logger.error("unhandled_exception", exc_info=(exc_type, value, tb))

    sys.excepthook = handle_exception


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a bound structlog logger. Prefer module-level `__name__`.

    The `cast` is honest rather than lazy: `structlog.get_logger` is typed as
    returning `Any` because the concrete class depends on the runtime
    configuration. `configure_logging` pins `wrapper_class=BoundLogger`, so this
    narrowing is guaranteed by construction -- and it is what gives every call
    site real completion and type checking.
    """
    return cast(structlog.stdlib.BoundLogger, structlog.get_logger(name))


def bind_request_context(**kwargs: Any) -> None:
    """Bind values visible to every subsequent log line in this request/task."""
    structlog.contextvars.bind_contextvars(**kwargs)


def clear_request_context() -> None:
    """Clear per-request context. Must run at the end of every request."""
    structlog.contextvars.clear_contextvars()


def get_request_context() -> MutableMapping[str, Any]:
    """Snapshot the currently bound context (handy in exception handlers)."""
    return structlog.contextvars.get_contextvars()
