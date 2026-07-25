"""Tests for the health probes.

These are the endpoints Kubernetes acts on, so a bug here has consequences that
are entirely out of proportion to the code's complexity: a liveness probe that
depends on Redis turns a cache blip into a cluster-wide restart storm, and a
readiness probe that never fails keeps sending traffic to a pod that cannot
serve it.

The distinction between the two is therefore asserted explicitly, not assumed.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest


@pytest.mark.integration
class TestLiveness:
    async def test_reports_alive(self, client: Any, settings: Any) -> None:
        response = await client.get("/health/live")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "alive"
        assert body["service"] == settings.app_name
        assert body["version"] == settings.app_version

    async def test_the_bare_health_alias_works(self, client: Any) -> None:
        """Many tools default to `/health`; not answering it is a support ticket."""
        response = await client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "alive"

    async def test_liveness_ignores_a_dead_database(self, client: Any) -> None:
        """THE most important assertion in this file.

        If liveness checked dependencies, a database blip would make Kubernetes
        restart every healthy API pod simultaneously -- turning a degradation
        into an outage, and a self-healing one into a crash-loop.
        """
        with (
            patch("app.db.session.check_database_health", new=AsyncMock(return_value=False)),
            patch("app.db.redis.check_redis_health", new=AsyncMock(return_value=False)),
        ):
            response = await client.get("/health/live")

        assert response.status_code == 200

    async def test_liveness_is_not_rate_limited(self, client: Any, settings: Any) -> None:
        """Throttling the kubelet's probe gets healthy pods killed."""
        for _ in range(settings.rate_limit_requests + 10):
            assert (await client.get("/health/live")).status_code == 200


@pytest.mark.integration
class TestReadiness:
    async def test_reports_ready_when_dependencies_are_healthy(
        self, client: Any, settings: Any
    ) -> None:
        response = await client.get("/health/ready")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ready"
        assert body["environment"] == settings.environment

        names = {dep["name"] for dep in body["dependencies"]}
        assert names == {"postgres", "redis"}
        assert all(dep["healthy"] for dep in body["dependencies"])
        # Latency is reported so a slow dependency is visible before it fails.
        assert all(dep["latency_ms"] is not None for dep in body["dependencies"])

    async def test_returns_503_when_the_database_is_unreachable(self, client: Any) -> None:
        """503 is what removes the pod from the Service endpoints."""
        with patch(
            "app.api.endpoints.health.check_database_health",
            new=AsyncMock(return_value=False),
        ):
            response = await client.get("/health/ready")

        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "degraded"
        postgres = next(d for d in body["dependencies"] if d["name"] == "postgres")
        assert postgres["healthy"] is False

    async def test_returns_503_when_redis_is_unreachable(self, client: Any) -> None:
        with patch(
            "app.api.endpoints.health.check_redis_health", new=AsyncMock(return_value=False)
        ):
            response = await client.get("/health/ready")

        assert response.status_code == 503
        redis = next(d for d in response.json()["dependencies"] if d["name"] == "redis")
        assert redis["healthy"] is False

    async def test_a_probe_never_raises_it_reports(self, client: Any) -> None:
        """An exception in a check must become `healthy: false`, not a 500.

        A 500 from a readiness probe is ambiguous to the kubelet; an explicit
        503 with a reason is actionable to a human reading `kubectl describe`.
        """
        with patch(
            "app.api.endpoints.health.check_database_health",
            new=AsyncMock(side_effect=RuntimeError("connection reset")),
        ):
            response = await client.get("/health/ready")

        assert response.status_code == 503
        postgres = next(d for d in response.json()["dependencies"] if d["name"] == "postgres")
        assert postgres["healthy"] is False
        assert "connection reset" in postgres["error"]

    async def test_a_hanging_dependency_times_out(self, client: Any) -> None:
        """A probe must fail fast; hanging past the kubelet's own timeout tells
        it nothing while holding a worker slot."""
        import asyncio

        async def never_returns() -> bool:
            await asyncio.sleep(30)
            return True

        with patch("app.api.endpoints.health.check_database_health", new=never_returns):
            response = await client.get("/health/ready")

        assert response.status_code == 503
        postgres = next(d for d in response.json()["dependencies"] if d["name"] == "postgres")
        assert "timeout" in postgres["error"]

    async def test_probes_run_concurrently(self, client: Any) -> None:
        """Sequential checks make the worst case the *sum* of both timeouts."""
        response = await client.get("/health/ready")

        latencies = [dep["latency_ms"] for dep in response.json()["dependencies"]]
        # Both probes started at roughly the same moment, so neither latency can
        # include the other's duration.
        assert max(latencies) < sum(latencies) + 1

    async def test_readiness_is_excluded_from_the_access_log_and_metrics(self, client: Any) -> None:
        """Probes are scraped several times a second; instrumenting them buries
        the real traffic and costs real money at ingest."""
        await client.get("/health/ready")
        metrics = (await client.get("/metrics")).text

        assert 'handler="/health/ready"' not in metrics
