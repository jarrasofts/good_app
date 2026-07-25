"""Shared pytest fixtures.

Strategy: **real infrastructure, disposable**. Integration tests run against a
genuine PostgreSQL and a genuine Redis, started as throwaway containers by
`testcontainers`. Mocking a database means testing your mock; the interesting
bugs in this application live in SQL semantics, index behaviour,
unique-constraint races and Redis TTLs -- none of which a stub reproduces.

Cost control:

* Containers are **session-scoped** -- started once for the whole run.
* State is reset **per test** by truncating tables and flushing Redis, which is
  milliseconds versus seconds for a container restart.

Docker is required only by tests marked `@pytest.mark.integration`. The unit
tests (the sanitiser, code generation, URL policy, the service layer with mocked
collaborators) run anywhere:

    pytest -m "not integration"

That is enforced structurally: `container_urls` is the only fixture that touches
Docker, and `reset_state` pulls the database fixtures lazily via
`request.getfixturevalue` so an unmarked test never triggers a container start.

Import discipline
-----------------
Nothing from `app` is imported at module scope. The database URL is only known
once the container is running, so an early import that snapshots configuration
would capture the wrong value. Every app import happens *inside* a fixture,
after the environment has been populated.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]

# The admin key used by every test that exercises the analytics endpoint.
TEST_API_KEY = "test-admin-api-key-please-do-not-use-in-prod"
TEST_IP_SALT = "test-ip-hash-salt"


# --------------------------------------------------------------------------- #
# Environment bootstrap (no Docker required)
# --------------------------------------------------------------------------- #
def _base_test_environment() -> dict[str, str]:
    """Environment shared by every test, independent of the containers."""
    return {
        "ENVIRONMENT": "test",
        "DEBUG": "false",
        "LOG_LEVEL": "WARNING",
        "LOG_JSON": "false",
        "BASE_URL": "http://testserver",
        "ADMIN_API_KEY": TEST_API_KEY,
        "IP_HASH_SALT": TEST_IP_SALT,
        "CORS_ORIGINS": "http://localhost:5173",
        # Telemetry off: exporters would try to reach a collector that is not
        # there and add seconds of retry delay to the suite.
        "OTEL_ENABLED": "false",
        "METRICS_ENABLED": "true",
        # Rate limits are deliberately *small* so the limiter is testable in a
        # handful of requests. Redis is flushed between tests, which resets the
        # sliding windows, so this does not leak between cases.
        "RATE_LIMIT_ENABLED": "true",
        "RATE_LIMIT_REQUESTS": "200",
        "RATE_LIMIT_WINDOW_SECONDS": "60",
        "RATE_LIMIT_WRITE_REQUESTS": "5",
        "RATE_LIMIT_WRITE_WINDOW_SECONDS": "60",
        # Trust one proxy hop so tests can drive the limiter with a synthetic
        # X-Forwarded-For and get one bucket per simulated client.
        "TRUSTED_PROXY_HOPS": "1",
        # Eager mode runs Celery tasks inline. That lets integration tests assert
        # on the *effect* (a row in click_events) instead of merely asserting
        # that `.delay()` was called.
        "CELERY_TASK_ALWAYS_EAGER": "true",
        "CACHE_TTL_SECONDS": "300",
        "NEGATIVE_CACHE_TTL_SECONDS": "10",
        "SHORT_CODE_LENGTH": "7",
        "BLOCK_PRIVATE_URL_TARGETS": "false",
    }


@pytest.fixture(scope="session", autouse=True)
def base_environment() -> Iterator[None]:
    """Populate the environment for every test. Requires no infrastructure.

    Autouse and Docker-free on purpose: the unit tests depend on this and on
    nothing else, so `pytest -m "not integration"` works on a laptop with no
    Docker daemon.
    """
    previous = dict(os.environ)
    os.environ.update(_base_test_environment())

    from app.core.config import get_settings

    get_settings.cache_clear()

    yield

    os.environ.clear()
    os.environ.update(previous)
    get_settings.cache_clear()


@pytest.fixture
def settings() -> Any:
    """The live `Settings` object.

    Function-scoped and re-read each time: once the containers start they
    overwrite DATABASE_URL/REDIS_URL and bust the settings cache, and pytest
    always sets up higher-scoped fixtures (the app, the client) first -- so an
    integration test sees the container-aware settings while a unit test sees
    the defaults it does not connect to anyway.
    """
    from app.core.config import get_settings

    return get_settings()


# --------------------------------------------------------------------------- #
# Containers (Docker required -- integration tests only)
# --------------------------------------------------------------------------- #
def _docker_available() -> bool:
    """True when a Docker daemon is reachable."""
    try:
        import docker

        docker.from_env().ping()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def container_urls(base_environment: None) -> Iterator[dict[str, str]]:
    """Start throwaway PostgreSQL and Redis containers for the session.

    The only fixture in the suite that needs Docker. Everything requiring real
    infrastructure depends on it transitively, so skipping here skips exactly
    the integration tests and nothing else.
    """
    if not _docker_available():
        pytest.skip(
            "Docker is not available; integration tests need PostgreSQL and Redis "
            "containers. Run the rest with `pytest -m 'not integration'`."
        )

    from testcontainers.postgres import PostgresContainer
    from testcontainers.redis import RedisContainer

    # `driver="asyncpg"` makes `get_connection_url()` emit the async DSN the app
    # expects; the sync (psycopg2) DSN is derived from it by Settings.
    postgres = PostgresContainer(
        "postgres:16-alpine",
        username="urlshortener",
        password="urlshortener",
        dbname="urlshortener_test",
        driver="asyncpg",
    )
    redis = RedisContainer("redis:7-alpine")

    with postgres, redis:
        redis_host = redis.get_container_host_ip()
        redis_port = redis.get_exposed_port(6379)
        urls = {
            "DATABASE_URL": postgres.get_connection_url(),
            "REDIS_URL": f"redis://{redis_host}:{redis_port}/0",
            "CELERY_BROKER_URL": f"redis://{redis_host}:{redis_port}/1",
            "CELERY_RESULT_BACKEND": f"redis://{redis_host}:{redis_port}/2",
        }
        os.environ.update(urls)

        # Bust the cache so the next `get_settings()` picks up the real URLs.
        from app.core.config import get_settings

        get_settings.cache_clear()

        yield urls


@pytest.fixture(scope="session")
def migrated_database(container_urls: dict[str, str]) -> Any:
    """Apply the real migration chain to the throwaway database.

    Running Alembic rather than `Base.metadata.create_all` means the test-suite
    validates the migrations on every run: a migration that does not apply
    cleanly fails here instead of in production.
    """
    from alembic.config import Config

    from alembic import command
    from app.core.config import get_settings

    settings = get_settings()

    alembic_cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(alembic_cfg, "head")

    # The Celery singleton was built at import time, before these URLs existed.
    from app.core.celery_app import celery_app, configure_celery_app

    configure_celery_app(celery_app, settings)

    return settings


# --------------------------------------------------------------------------- #
# Application under test
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="session")
async def app(migrated_database: Any) -> AsyncIterator[Any]:
    """The real FastAPI application, with its real lifespan executed.

    Session-scoped for two reasons:

    * `prometheus_client` uses a global registry -- instrumenting a second app
      would raise "Duplicated timeseries in CollectorRegistry".
    * The lifespan opens the connection pools; rebuilding them per test would
      dominate the runtime.

    Isolation is provided by `reset_state` below, not by rebuilding the app.
    """
    from app.main import create_app

    application = create_app(migrated_database)

    # `httpx.ASGITransport` does not run lifespan events, so we drive the
    # context manager ourselves. Without this the engine and Redis pool are
    # never created and `/health/ready` reports a false negative.
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture(scope="session")
async def client(app: Any) -> AsyncIterator[Any]:
    """An `httpx.AsyncClient` bound directly to the ASGI app (no sockets)."""
    import httpx

    # `raise_app_exceptions=False` so a 500 comes back as a response we can
    # assert on, exactly as a real client would see it.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        # Critical for the redirect tests: we assert on the 301 itself, not on
        # whatever the destination returns.
        follow_redirects=False,
        timeout=10.0,
    ) as async_client:
        yield async_client


@pytest.fixture(scope="session")
async def db_engine(app: Any) -> AsyncIterator[Any]:
    """The application's own async engine (already created by the lifespan)."""
    from app.db.session import get_engine

    yield get_engine()


@pytest.fixture
async def db_session(db_engine: Any) -> AsyncIterator[Any]:
    """A session for tests that need to set up or inspect data directly."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    async with factory() as session:
        yield session


@pytest.fixture
async def redis_client(app: Any) -> AsyncIterator[Any]:
    """The application's Redis client."""
    from app.db.redis import get_redis_client

    yield get_redis_client()


# --------------------------------------------------------------------------- #
# Per-test isolation
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def reset_state(request: pytest.FixtureRequest) -> None:
    """Autouse gate that resets state before every *integration* test.

    Deliberately **synchronous**. It pulls the async worker fixture below only
    for tests marked `integration`, which has two effects:

    * a unit test never resolves `db_engine`, so no container is ever started
      and `pytest -m "not integration"` needs no Docker;
    * a synchronous unit test is never handed an async fixture, which would
      otherwise leave an un-awaited async generator behind.
    """
    if "integration" in request.keywords:
        request.getfixturevalue("_clean_integration_state")


@pytest.fixture
async def _clean_integration_state(db_engine: Any, redis_client: Any) -> AsyncIterator[None]:
    """Truncate the tables and flush Redis.

    `TRUNCATE ... RESTART IDENTITY CASCADE` is dramatically faster than DELETE
    on PostgreSQL and also resets the sequences, so tests can assert on ids.

    Flushing Redis is what makes the tight rate limits above safe: each test
    starts with empty sliding windows and an empty cache.
    """
    from sqlalchemy import text

    async with db_engine.begin() as connection:
        await connection.execute(
            text("TRUNCATE TABLE click_events, links RESTART IDENTITY CASCADE")
        )
    await redis_client.flushdb()

    yield


# --------------------------------------------------------------------------- #
# Convenience helpers
# --------------------------------------------------------------------------- #
@pytest.fixture
def admin_headers() -> dict[str, str]:
    """Headers carrying a valid admin API key."""
    return {"X-API-Key": TEST_API_KEY}


@pytest.fixture
def unique_client_headers() -> dict[str, str]:
    """A distinct simulated client IP, so one test cannot exhaust another's budget."""
    return {"X-Forwarded-For": f"203.0.113.{uuid.uuid4().int % 250 + 1}"}


@pytest.fixture
async def created_link(client: Any) -> dict[str, Any]:
    """Create one link through the public API and return the response body."""
    response = await client.post("/api/links", json={"long_url": "https://example.com/destination"})
    assert response.status_code == 201, response.text
    return dict(response.json())


@pytest.fixture
def anyio_backend() -> str:
    """Force anyio-based libraries onto asyncio (never trio) in this suite."""
    return "asyncio"
