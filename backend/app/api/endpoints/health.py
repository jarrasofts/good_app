"""Liveness and readiness probes.

The distinction is the whole point (see `app.schemas.health` for the rationale):

* `/health/live` never touches a dependency, so a Redis outage cannot cause a
  cluster-wide restart storm.
* `/health/ready` checks PostgreSQL and Redis and returns **503** when either is
  down, which removes the pod from the Service endpoints until it recovers.

Both are excluded from tracing, access logs and rate limiting.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Response, status

from app.api.deps import AppSettings
from app.core.metrics import DEPENDENCY_UP
from app.db.redis import check_redis_health
from app.db.session import check_database_health
from app.schemas.health import DependencyStatus, LivenessResponse, ReadinessResponse

router = APIRouter(tags=["health"])

# A probe must fail fast. Kubernetes' own timeoutSeconds is 1-3s; hanging longer
# than that just delays the verdict without adding information.
PROBE_TIMEOUT_SECONDS = 2.0

# PEP 695 `type` statement (Python 3.12+): lazily evaluated, so it costs nothing
# at import and needs no `from __future__` dance.
type HealthCheck = Callable[[], Awaitable[bool]]


@router.get(
    "/health/live",
    response_model=LivenessResponse,
    summary="Liveness probe",
    include_in_schema=False,
)
async def liveness(settings: AppSettings) -> LivenessResponse:
    """Return 200 as long as the event loop is responsive."""
    return LivenessResponse(service=settings.app_name, version=settings.app_version)


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Readiness probe",
    include_in_schema=False,
)
async def readiness(settings: AppSettings, response: Response) -> ReadinessResponse:
    """Check every dependency required to serve traffic."""
    # Probed concurrently: sequential checks would make the probe's worst-case
    # latency the *sum* of both timeouts.
    postgres, redis = await asyncio.gather(
        _probe("postgres", check_database_health),
        _probe("redis", check_redis_health),
    )

    dependencies = [postgres, redis]
    healthy = all(dep.healthy for dep in dependencies)

    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return ReadinessResponse(
        status="ready" if healthy else "degraded",
        service=settings.app_name,
        version=settings.app_version,
        environment=settings.environment,
        dependencies=dependencies,
    )


@router.get("/health", include_in_schema=False)
async def health_alias(settings: AppSettings) -> LivenessResponse:
    """Convenience alias for `/health/live` (many tools default to `/health`)."""
    return LivenessResponse(service=settings.app_name, version=settings.app_version)


async def _probe(name: str, check: HealthCheck) -> DependencyStatus:
    """Run one dependency check with a hard timeout, recording latency."""
    started = time.perf_counter()
    try:
        healthy = bool(await asyncio.wait_for(check(), timeout=PROBE_TIMEOUT_SECONDS))
        error = None
    except TimeoutError:
        healthy, error = False, f"timeout after {PROBE_TIMEOUT_SECONDS}s"
    except Exception as exc:
        healthy, error = False, str(exc)

    DEPENDENCY_UP.labels(dependency=name).set(1 if healthy else 0)
    return DependencyStatus(
        name=name,
        healthy=healthy,
        latency_ms=round((time.perf_counter() - started) * 1000, 2),
        error=error,
    )
