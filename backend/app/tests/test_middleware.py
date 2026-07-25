"""Tests for the cross-cutting middleware.

These are the controls that protect every endpoint, so they get first-class
tests rather than being assumed to work.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import pytest

# The event-loop scope is set globally in pyproject.toml
# (`asyncio_default_test_loop_scope = "session"`), so no per-module mark
# is needed -- and a module-level mark would wrongly apply the asyncio
# marker to the synchronous tests in this file too.


# =========================================================================== #
# Correlation id
# =========================================================================== #
@pytest.mark.integration
class TestCorrelationId:
    async def test_generates_a_request_id_when_none_is_supplied(self, client: Any) -> None:
        response = await client.get("/health/live")

        request_id = response.headers["x-request-id"]
        # A parseable UUID4 -- not a counter an attacker could use to infer load.
        uuid.UUID(request_id)
        assert response.headers["x-correlation-id"] == request_id

    async def test_echoes_a_valid_inbound_request_id(self, client: Any) -> None:
        """Honouring an upstream id keeps a distributed trace whole."""
        incoming = "edge-gateway-0123456789abcdef"
        response = await client.get("/health/live", headers={"X-Request-Id": incoming})
        assert response.headers["x-request-id"] == incoming

    @pytest.mark.parametrize(
        "hostile",
        [
            "abc\r\nSet-Cookie: admin=1",  # header injection
            "<script>alert(1)</script>",
            "short",  # below the 8-character minimum
            "x" * 200,  # over the length cap
            "has spaces",
        ],
    )
    async def test_replaces_hostile_inbound_ids(self, client: Any, hostile: str) -> None:
        """The id is reflected in a response header, so it must be validated."""
        response = await client.get("/health/live", headers={"X-Request-Id": hostile})

        returned = response.headers["x-request-id"]
        assert returned != hostile
        uuid.UUID(returned)

    async def test_request_id_appears_in_error_bodies(self, client: Any) -> None:
        response = await client.get("/api/analytics")  # 401
        assert response.json()["request_id"] == response.headers["x-request-id"]

    async def test_adds_a_server_timing_header(self, client: Any) -> None:
        response = await client.get("/health/live")
        assert response.headers["x-response-time"].endswith("ms")


# =========================================================================== #
# Security headers
# =========================================================================== #
@pytest.mark.integration
class TestSecurityHeaders:
    async def test_applies_the_full_header_set(self, client: Any) -> None:
        response = await client.get("/health/live")

        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["cross-origin-opener-policy"] == "same-origin"
        assert "geolocation=()" in response.headers["permissions-policy"]
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]

    async def test_headers_are_present_on_error_responses_too(self, client: Any) -> None:
        """A 4xx is exactly when a browser is most likely to render something."""
        response = await client.get("/api/analytics")
        assert response.status_code == 401
        assert response.headers["x-content-type-options"] == "nosniff"

    async def test_docs_get_a_relaxed_policy(self, client: Any) -> None:
        """Swagger UI needs its bundle; data endpoints still get `default-src 'none'`."""
        response = await client.get("/docs")
        assert "cdn.jsdelivr.net" in response.headers["content-security-policy"]

    async def test_server_header_does_not_leak_the_stack(self, client: Any) -> None:
        response = await client.get("/health/live")
        assert "uvicorn" not in response.headers.get("server", "").lower()

    async def test_hsts_is_off_without_tls(self, client: Any) -> None:
        response = await client.get("/health/live")
        assert "strict-transport-security" not in response.headers


# =========================================================================== #
# CORS
# =========================================================================== #
@pytest.mark.integration
class TestCors:
    async def test_allows_the_configured_frontend_origin(self, client: Any) -> None:
        response = await client.options(
            "/api/links",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "http://localhost:5173"

    async def test_rejects_an_unlisted_origin(self, client: Any) -> None:
        response = await client.get("/health/live", headers={"Origin": "https://evil.example.com"})
        # Starlette simply omits the header, which is what makes the browser
        # block the response.
        assert "access-control-allow-origin" not in response.headers

    async def test_exposes_the_headers_the_spa_needs(self, client: Any) -> None:
        response = await client.options(
            "/api/links",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "x-api-key",
            },
        )
        assert "x-api-key" in response.headers["access-control-allow-headers"].lower()


# =========================================================================== #
# Rate limiting
# =========================================================================== #
@pytest.mark.integration
class TestRateLimiting:
    async def test_write_budget_is_enforced(self, client: Any, settings: Any) -> None:
        """POST is limited far more tightly than GET: it costs a database write."""
        headers = {"X-Forwarded-For": "198.51.100.10"}
        limit = settings.rate_limit_write_requests

        statuses = []
        for index in range(limit + 2):
            response = await client.post(
                "/api/links",
                json={"long_url": f"https://example.com/rl{index}"},
                headers=headers,
            )
            statuses.append(response.status_code)

        assert statuses[:limit] == [201] * limit
        assert statuses[limit:] == [429, 429]

    async def test_429_body_and_headers(self, client: Any, settings: Any) -> None:
        headers = {"X-Forwarded-For": "198.51.100.11"}
        for index in range(settings.rate_limit_write_requests):
            await client.post(
                "/api/links", json={"long_url": f"https://example.com/h{index}"}, headers=headers
            )

        response = await client.post(
            "/api/links", json={"long_url": "https://example.com/over"}, headers=headers
        )

        assert response.status_code == 429
        body = response.json()
        assert body["code"] == "rate_limit_exceeded"
        assert body["request_id"]
        # A precise Retry-After beats a guess: clients back off correctly.
        assert int(response.headers["retry-after"]) >= 1
        assert response.headers["x-ratelimit-limit"] == str(settings.rate_limit_write_requests)
        assert response.headers["x-ratelimit-remaining"] == "0"

    async def test_buckets_are_per_client(self, client: Any, settings: Any) -> None:
        """One noisy client must not exhaust everyone else's budget."""
        noisy = {"X-Forwarded-For": "198.51.100.20"}
        for index in range(settings.rate_limit_write_requests + 1):
            await client.post(
                "/api/links", json={"long_url": f"https://example.com/n{index}"}, headers=noisy
            )

        quiet = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/quiet"},
            headers={"X-Forwarded-For": "198.51.100.21"},
        )
        assert quiet.status_code == 201

    async def test_successful_responses_advertise_the_remaining_budget(self, client: Any) -> None:
        response = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/budget"},
            headers={"X-Forwarded-For": "198.51.100.30"},
        )
        assert int(response.headers["x-ratelimit-remaining"]) >= 0
        assert response.headers["ratelimit-limit"]

    async def test_reads_use_a_separate_larger_budget(
        self, client: Any, settings: Any, created_link: dict[str, Any]
    ) -> None:
        """Exhausting the write budget must not block redirects."""
        headers = {"X-Forwarded-For": "198.51.100.40"}
        for index in range(settings.rate_limit_write_requests + 1):
            await client.post(
                "/api/links", json={"long_url": f"https://example.com/r{index}"}, headers=headers
            )

        redirect = await client.get(f"/{created_link['short_code']}", headers=headers)
        assert redirect.status_code == 301

    async def test_health_and_metrics_are_never_limited(self, client: Any, settings: Any) -> None:
        """Throttling a liveness probe gets healthy pods restarted."""
        headers = {"X-Forwarded-For": "198.51.100.50"}
        for _ in range(settings.rate_limit_requests + 5):
            response = await client.get("/health/live", headers=headers)
            assert response.status_code == 200

    async def test_fails_open_when_redis_is_unavailable(
        self, client: Any, created_link: dict[str, Any]
    ) -> None:
        """Availability beats perfect enforcement for a public redirector.

        The `failed_open` counter is what stops this degradation from being
        invisible -- see the alert rule in monitoring/alerting-rules.yml.
        """
        from redis.exceptions import ConnectionError as RedisConnectionError

        # `register_script` is the first Redis call the limiter makes, so failing
        # it exercises exactly the branch a real outage would hit.
        with patch(
            "redis.asyncio.Redis.register_script",
            side_effect=RedisConnectionError("redis is down"),
        ):
            response = await client.get(f"/{created_link['short_code']}")

        assert response.status_code == 301

    async def test_spoofed_forwarded_for_cannot_escape_the_bucket(
        self, client: Any, settings: Any
    ) -> None:
        """With TRUSTED_PROXY_HOPS=1 only the right-most entry is trusted.

        A client that prepends fake hops still lands in the same bucket, because
        we count from the right (the value our own proxy appended).
        """
        limit = settings.rate_limit_write_requests
        for index in range(limit):
            response = await client.post(
                "/api/links",
                json={"long_url": f"https://example.com/s{index}"},
                headers={"X-Forwarded-For": f"1.2.3.{index}, 198.51.100.60"},
            )
            assert response.status_code == 201

        blocked = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/spoof"},
            headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.60"},
        )
        assert blocked.status_code == 429
