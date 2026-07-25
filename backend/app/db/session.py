"""Async SQLAlchemy engine and session management.

The engine is created **lazily** rather than at import time. That matters for
two reasons:

1. Importing a module must never open a socket -- otherwise `alembic`, `pytest`
   collection and `python -c "import app"` all try to reach PostgreSQL.
2. The test-suite configures the database URL *after* collection (testcontainers
   only hand out a port once they are running).

A synchronous engine is also provided here for Alembic; the Celery worker builds
its own (see `app.core.celery_app`) so the web image never pays for it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _engine_kwargs(settings: Settings) -> dict[str, Any]:
    """Build the engine keyword arguments for the current environment."""
    kwargs: dict[str, Any] = {
        "echo": settings.database_echo,
        # `pool_pre_ping` issues a cheap SELECT 1 before handing out a pooled
        # connection. It is the difference between "one request fails after an
        # RDS failover" and "every request fails until the pod restarts".
        "pool_pre_ping": True,
        "connect_args": {
            "server_settings": {
                # Statement timeout is enforced by PostgreSQL itself, so it also
                # protects against a client that stops reading.
                "statement_timeout": str(settings.database_statement_timeout_ms),
                # Shows up in pg_stat_activity -- invaluable when hunting for
                # which workload is holding a lock.
                "application_name": f"{settings.app_name}-api",
                "jit": "off",  # JIT hurts short OLTP queries far more than it helps
            },
            "timeout": settings.database_pool_timeout_seconds,
            # asyncpg caches prepared statements per connection. PgBouncer in
            # transaction mode breaks that, so we keep the cache small and
            # disable statement name reuse-sensitive behaviour by default.
            "statement_cache_size": 0,
        },
    }

    if settings.is_testing:
        # NullPool opens (and closes) a connection per checkout. In tests each
        # case runs in its own event loop, and a pooled asyncpg connection bound
        # to a closed loop raises "attached to a different loop".
        kwargs["poolclass"] = NullPool
    else:
        kwargs.update(
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            pool_timeout=settings.database_pool_timeout_seconds,
            # Recycle below any proxy/RDS idle timeout so we never hand out a
            # connection the server has already closed.
            pool_recycle=settings.database_pool_recycle_seconds,
        )
    return kwargs


def get_engine() -> AsyncEngine:
    """Return the process-wide async engine, creating it on first use."""
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(settings.database_url, **_engine_kwargs(settings))
        logger.info(
            "database_engine_created",
            pool_size=settings.database_pool_size if not settings.is_testing else "null_pool",
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the process-wide session factory."""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            # `expire_on_commit=False` is essential in async code: with the
            # default, touching any attribute after `commit()` triggers a lazy
            # refresh, which in async-land raises MissingGreenlet.
            expire_on_commit=False,
            autoflush=False,
        )
    return _session_factory


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a request-scoped session.

    Transaction policy: the session is opened per request and rolled back on any
    exception. Endpoints commit explicitly, which keeps the commit boundary
    visible in the code that owns the business invariant rather than hidden in
    middleware.
    """
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
        except Exception:
            # Rollback before the connection returns to the pool; otherwise the
            # next borrower inherits a poisoned transaction.
            await session.rollback()
            raise
        finally:
            await session.close()


async def dispose_engine() -> None:
    """Close all pooled connections. Called from the app lifespan on shutdown."""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        logger.info("database_engine_disposed")
    _engine = None
    _session_factory = None


async def check_database_health() -> bool:
    """Cheap readiness probe: can we round-trip a query right now?"""
    from sqlalchemy import text

    try:
        async with get_engine().connect() as connection:
            await connection.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.warning("database_health_check_failed", error=str(exc))
        return False
