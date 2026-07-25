"""Celery application and click-event tasks.

Why a queue at all for something as small as "increment a counter"?

A redirect is the hot path: it must be a cache read plus a 301, nothing else.
Writing a row to PostgreSQL on every redirect couples redirect *availability*
and *latency* to the write capacity of the primary database -- the exact thing
that falls over first under a traffic spike. Publishing to Redis is ~50µs and
fire-and-forget, and if the broker is down we drop analytics rather than break
redirects (an explicit, documented trade-off; see docs/ADR.md).

The worker is **synchronous** on purpose. Celery's default pool is pre-fork; an
async engine inside a forked worker means one event loop per process for a
workload that is a single INSERT. psycopg2 + a small connection pool is simpler
and faster here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from celery import Celery
from celery.signals import setup_logging, worker_process_init, worker_process_shutdown
from sqlalchemy import Engine, create_engine, insert, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.core.metrics import CLICK_EVENTS_PERSISTED

logger = get_logger(__name__)


def create_celery_app(settings: Settings | None = None) -> Celery:
    """Build and configure the Celery application."""
    settings = settings or get_settings()

    app = Celery(settings.app_name)
    configure_celery_app(app, settings)
    return app


def configure_celery_app(app: Celery, settings: Settings | None = None) -> Celery:
    """(Re)apply settings to a Celery app.

    Exposed separately so the test-suite can re-configure the singleton after
    testcontainers hand out their real broker URL.
    """
    settings = settings or get_settings()

    app.conf.update(
        broker_url=settings.celery_broker_url,
        result_backend=settings.celery_result_backend,
        # JSON only. Pickle would let anyone who can write to the broker execute
        # arbitrary code in the worker -- a well known Celery RCE footgun.
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        task_default_queue=settings.celery_task_queue,
        task_routes={"app.core.celery_app.*": {"queue": settings.celery_task_queue}},
        # ack *after* the task body succeeds, so a worker crash re-delivers the
        # message instead of silently losing the click.
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        # With acks_late, prefetching many messages means a crash re-queues a
        # large batch and stalls. 1 keeps the blast radius minimal and makes
        # horizontal scaling linear.
        worker_prefetch_multiplier=1,
        worker_max_tasks_per_child=1000,  # bounds any slow memory leak
        task_soft_time_limit=settings.celery_task_soft_time_limit,
        task_time_limit=settings.celery_task_time_limit,
        # Celery 6 changes the default; setting it explicitly silences the
        # deprecation warning and keeps startup resilient to a slow broker.
        broker_connection_retry_on_startup=True,
        broker_transport_options={"visibility_timeout": 3600},
        result_expires=3600,
        task_always_eager=settings.celery_task_always_eager,
        # Surface task exceptions in eager (test) mode instead of swallowing them.
        task_eager_propagates=settings.celery_task_always_eager,
        worker_send_task_events=True,
        task_send_sent_event=True,
    )
    return app


celery_app = create_celery_app()


# --------------------------------------------------------------------------- #
# Worker-local database plumbing
# --------------------------------------------------------------------------- #

_engine: Engine | None = None
_SessionFactory: sessionmaker[Session] | None = None


def get_worker_session_factory() -> sessionmaker[Session]:
    """Lazily build the worker's synchronous session factory.

    Lazy because the module is imported by the *web* process too (to publish
    tasks), and that process must not open a second, unused connection pool.
    """
    global _engine, _SessionFactory

    if _SessionFactory is None:
        settings = get_settings()
        _engine = create_engine(
            settings.sync_database_url,
            # Small pool: each worker process handles one task at a time.
            pool_size=5,
            max_overflow=5,
            pool_pre_ping=True,  # transparently replaces connections killed by a failover
            pool_recycle=settings.database_pool_recycle_seconds,
            future=True,
            connect_args={
                "connect_timeout": 5,
                "options": f"-c statement_timeout={settings.database_statement_timeout_ms}",
                "application_name": f"{settings.app_name}-worker",
            },
        )
        _SessionFactory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _SessionFactory


@worker_process_init.connect
def _init_worker_process(**_: Any) -> None:
    """Reset per-process state after the pre-fork.

    Sockets inherited across `fork()` are shared between processes and lead to
    corrupted protocol state ("server sent data for a different query"). Disposing
    the engine forces each child to open its own connections.
    """
    global _engine, _SessionFactory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionFactory = None

    try:
        from opentelemetry.instrumentation.celery import CeleryInstrumentor

        # Must be instrumented per worker process, after the fork.
        CeleryInstrumentor().instrument()
    except Exception:  # pragma: no cover - optional dependency
        logger.debug("celery_otel_instrumentation_skipped")


@worker_process_shutdown.connect
def _shutdown_worker_process(**_: Any) -> None:
    global _engine
    if _engine is not None:
        _engine.dispose()
        _engine = None


@setup_logging.connect
def _configure_worker_logging(**_: Any) -> None:
    """Replace Celery's logging config with ours so worker logs are JSON too."""
    configure_logging(get_settings())


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #


@celery_app.task(
    name="app.core.celery_app.log_click_event",
    bind=True,
    # A transient DB blip (failover, connection storm) must not lose the event.
    autoretry_for=(OperationalError,),
    retry_backoff=True,
    retry_backoff_max=60,
    retry_jitter=True,
    max_retries=5,
    acks_late=True,
)
def log_click_event(
    self: Any,
    short_code: str,
    occurred_at: str,
    referrer: str | None = None,
    user_agent: str | None = None,
    ip_hash: str | None = None,
) -> dict[str, Any]:
    """Persist a single click event.

    Arguments are all JSON-serialisable primitives -- never ORM objects. A task
    payload is a wire format: it must survive a rolling deploy where the
    producer and consumer run different code versions.

    Returns a small dict so the result backend gives operators something useful
    when inspecting a task by id.
    """
    from app.db.models import ClickEvent, Link  # local import avoids a cycle

    session_factory = get_worker_session_factory()
    timestamp = _parse_timestamp(occurred_at)

    with session_factory() as session:
        link_id = session.execute(
            # Parameterised via bind params -- never string interpolation.
            select(Link.id).where(Link.short_code == short_code)
        ).scalar_one_or_none()

        if link_id is None:
            # The link was deleted between the redirect and this task running,
            # or someone is fuzzing short codes. Not an error worth retrying.
            CLICK_EVENTS_PERSISTED.labels(status="unknown_link").inc()
            logger.warning("click_event_unknown_link", short_code=short_code)
            return {"status": "unknown_link", "short_code": short_code}

        session.execute(
            insert(ClickEvent).values(
                link_id=link_id,
                short_code=short_code,
                occurred_at=timestamp,
                referrer=_truncate(referrer, 2048),
                user_agent=_truncate(user_agent, 512),
                ip_hash=ip_hash,
            )
        )
        session.commit()

    CLICK_EVENTS_PERSISTED.labels(status="ok").inc()
    logger.info(
        "click_event_persisted",
        short_code=short_code,
        link_id=link_id,
        task_id=getattr(self.request, "id", None),
    )
    return {"status": "ok", "short_code": short_code, "link_id": link_id}


@celery_app.task(
    name="app.core.celery_app.log_click_events_batch",
    bind=True,
    autoretry_for=(OperationalError,),
    retry_backoff=True,
    max_retries=5,
    acks_late=True,
)
def log_click_events_batch(self: Any, events: list[dict[str, Any]]) -> dict[str, Any]:
    """Persist many click events in one transaction.

    At high volume, one task (and one INSERT round-trip) per click becomes the
    bottleneck. This variant lets an edge collector buffer N events and hand
    them over as a single multi-row INSERT, which is roughly an order of
    magnitude cheaper per event. `log_click_event` remains the default because
    it has the lowest latency and the simplest failure semantics.
    """
    from app.db.models import ClickEvent, Link

    if not events:
        return {"status": "ok", "inserted": 0}

    session_factory = get_worker_session_factory()
    codes = {event["short_code"] for event in events}

    with session_factory() as session:
        rows = session.execute(select(Link.id, Link.short_code).where(Link.short_code.in_(codes)))
        id_by_code = {short_code: link_id for link_id, short_code in rows}

        payload = [
            {
                "link_id": id_by_code[event["short_code"]],
                "short_code": event["short_code"],
                "occurred_at": _parse_timestamp(event["occurred_at"]),
                "referrer": _truncate(event.get("referrer"), 2048),
                "user_agent": _truncate(event.get("user_agent"), 512),
                "ip_hash": event.get("ip_hash"),
            }
            for event in events
            if event["short_code"] in id_by_code
        ]

        skipped = len(events) - len(payload)
        if payload:
            session.execute(insert(ClickEvent), payload)
            session.commit()

    CLICK_EVENTS_PERSISTED.labels(status="ok").inc(len(payload))
    if skipped:
        CLICK_EVENTS_PERSISTED.labels(status="unknown_link").inc(skipped)

    logger.info(
        "click_events_batch_persisted",
        inserted=len(payload),
        skipped=skipped,
        task_id=getattr(self.request, "id", None),
    )
    return {"status": "ok", "inserted": len(payload), "skipped": skipped}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, always returning a timezone-aware UTC value.

    Naive datetimes in a `TIMESTAMPTZ` column are interpreted using the server's
    timezone -- a subtle, hard to debug source of off-by-hours analytics.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        logger.warning("click_event_bad_timestamp", value=value)
        return datetime.now(UTC)

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _truncate(value: str | None, limit: int) -> str | None:
    """Bound attacker-controlled strings before they reach the database."""
    if value is None:
        return None
    return value[:limit]
