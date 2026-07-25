"""Tests for `GET /api/analytics`.

Two concerns, both security-relevant:

* **Authentication** -- the endpoint exposes aggregate business data and must be
  unreachable without the admin key, with no oracle that leaks whether a key is
  close to correct.
* **Aggregation correctness** -- ordering, the `limit`, and (most importantly)
  the 24-hour window boundary. An off-by-one there silently reports the wrong
  numbers, which is worse than an outage because nobody notices.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

# The event-loop scope is set globally in pyproject.toml
# (`asyncio_default_test_loop_scope = "session"`), so no per-module mark
# is needed -- and a module-level mark would wrongly apply the asyncio
# marker to the synchronous tests in this file too.


async def _seed(
    db_session: Any,
    *,
    short_code: str,
    long_url: str = "https://example.com/seed",
    clicks: int = 0,
    age: timedelta = timedelta(minutes=5),
) -> None:
    """Insert a link plus `clicks` click events at `now - age`."""
    from app.db.models import ClickEvent, Link

    link = Link(short_code=short_code, long_url=long_url, is_custom=False)
    db_session.add(link)
    await db_session.flush()

    occurred_at = datetime.now(UTC) - age
    for _ in range(clicks):
        db_session.add(
            ClickEvent(
                link_id=link.id,
                short_code=short_code,
                occurred_at=occurred_at,
                referrer=None,
                user_agent="seed",
                ip_hash=None,
            )
        )
    await db_session.commit()


# =========================================================================== #
# Authentication
# =========================================================================== #
@pytest.mark.integration
class TestAnalyticsAuth:
    async def test_rejects_a_request_without_a_key(self, client: Any) -> None:
        response = await client.get("/api/analytics")

        assert response.status_code == 401
        assert response.json()["code"] == "unauthorized"
        # A challenge header tells well-behaved clients how to authenticate.
        assert response.headers["www-authenticate"].startswith("ApiKey")

    @pytest.mark.parametrize(
        "key",
        [
            "",
            "wrong",
            "test-admin-api-key-please-do-not-use-in-pro",  # a prefix of the real key
            "test-admin-api-key-please-do-not-use-in-prodX",  # the real key plus a char
            "TEST-ADMIN-API-KEY-PLEASE-DO-NOT-USE-IN-PROD",  # wrong case
        ],
    )
    async def test_rejects_wrong_keys(self, client: Any, key: str) -> None:
        response = await client.get("/api/analytics", headers={"X-API-Key": key})
        assert response.status_code == 401

    async def test_non_ascii_key_is_rejected_not_crashed(self) -> None:
        """A non-ASCII key must 401, never 500.

        `hmac.compare_digest` raises TypeError on non-ASCII `str` inputs, which
        would surface as a 500 -- so the dependency compares bytes. Tested
        against the dependency directly rather than through the HTTP client:
        httpx refuses to encode a non-ASCII header, so the request would never
        reach the server and the test would pass for the wrong reason.
        """
        from fastapi import HTTPException

        from app.core.config import get_settings
        from app.core.security import require_api_key

        with pytest.raises(HTTPException) as exc_info:
            await require_api_key(api_key="ünïcödé-key", settings=get_settings())

        assert exc_info.value.status_code == 401

    async def test_error_body_is_identical_for_missing_and_wrong_keys(self, client: Any) -> None:
        """No oracle: the response must not reveal whether a key exists."""
        missing = await client.get("/api/analytics")
        wrong = await client.get("/api/analytics", headers={"X-API-Key": "nope"})

        assert missing.status_code == wrong.status_code
        assert missing.json()["detail"] == wrong.json()["detail"]

    async def test_accepts_the_correct_key(
        self, client: Any, admin_headers: dict[str, str]
    ) -> None:
        response = await client.get("/api/analytics", headers=admin_headers)
        assert response.status_code == 200

    async def test_response_is_never_cached(
        self, client: Any, admin_headers: dict[str, str]
    ) -> None:
        """Privileged data must not land in a shared cache or on disk."""
        response = await client.get("/api/analytics", headers=admin_headers)
        assert "no-store" in response.headers["cache-control"]
        assert "private" in response.headers["cache-control"]


# =========================================================================== #
# Aggregation
# =========================================================================== #
@pytest.mark.integration
class TestAnalyticsAggregation:
    async def test_empty_dataset_returns_an_empty_report(
        self, client: Any, admin_headers: dict[str, str]
    ) -> None:
        response = await client.get("/api/analytics", headers=admin_headers)

        body = response.json()
        assert body["items"] == []
        assert body["total_clicks"] == 0
        assert body["window_hours"] == 24
        assert body["generated_at"]

    async def test_orders_by_click_count_descending(
        self, client: Any, db_session: Any, admin_headers: dict[str, str], settings: Any
    ) -> None:
        await _seed(db_session, short_code="popular", clicks=10)
        await _seed(db_session, short_code="medium", clicks=5)
        await _seed(db_session, short_code="quiet", clicks=1)
        await _seed(db_session, short_code="unclicked", clicks=0)

        body = (await client.get("/api/analytics", headers=admin_headers)).json()

        codes = [item["short_code"] for item in body["items"]]
        # Links with zero clicks in the window are not "most visited".
        assert codes == ["popular", "medium", "quiet"]
        assert [item["clicks"] for item in body["items"]] == [10, 5, 1]
        assert body["total_clicks"] == 16
        assert body["items"][0]["short_url"] == f"{settings.public_base_url}/popular"

    async def test_returns_at_most_ten_links_by_default(
        self, client: Any, db_session: Any, admin_headers: dict[str, str]
    ) -> None:
        for index in range(15):
            await _seed(db_session, short_code=f"link{index:02d}", clicks=index + 1)

        body = (await client.get("/api/analytics", headers=admin_headers)).json()

        assert len(body["items"]) == 10
        # The ten *most* clicked, not the first ten found.
        assert body["items"][0]["short_code"] == "link14"
        assert body["items"][-1]["short_code"] == "link05"

    async def test_limit_query_parameter(
        self, client: Any, db_session: Any, admin_headers: dict[str, str]
    ) -> None:
        for index in range(5):
            await _seed(db_session, short_code=f"lim{index}", clicks=index + 1)

        body = (await client.get("/api/analytics?limit=2", headers=admin_headers)).json()
        assert len(body["items"]) == 2

    @pytest.mark.parametrize("limit", [0, -1, 101, "abc"])
    async def test_rejects_invalid_limits(
        self, client: Any, admin_headers: dict[str, str], limit: Any
    ) -> None:
        response = await client.get(f"/api/analytics?limit={limit}", headers=admin_headers)
        assert response.status_code == 422

    async def test_excludes_clicks_outside_the_window(
        self, client: Any, db_session: Any, admin_headers: dict[str, str]
    ) -> None:
        """The window boundary is the subtlest correctness property here."""
        await _seed(db_session, short_code="recent", clicks=3, age=timedelta(hours=1))
        await _seed(db_session, short_code="stale", clicks=99, age=timedelta(hours=25))

        body = (await client.get("/api/analytics", headers=admin_headers)).json()

        codes = [item["short_code"] for item in body["items"]]
        assert codes == ["recent"]
        assert body["total_clicks"] == 3

    async def test_window_hours_parameter_widens_the_report(
        self, client: Any, db_session: Any, admin_headers: dict[str, str]
    ) -> None:
        await _seed(db_session, short_code="oldlink", clicks=4, age=timedelta(hours=30))

        default_window = (await client.get("/api/analytics", headers=admin_headers)).json()
        assert default_window["items"] == []

        wide_window = (
            await client.get("/api/analytics?window_hours=48", headers=admin_headers)
        ).json()
        assert [item["short_code"] for item in wide_window["items"]] == ["oldlink"]
        assert wide_window["window_hours"] == 48

    async def test_reports_last_click_timestamp(
        self, client: Any, db_session: Any, admin_headers: dict[str, str]
    ) -> None:
        await _seed(db_session, short_code="timed", clicks=2, age=timedelta(minutes=10))

        body = (await client.get("/api/analytics", headers=admin_headers)).json()

        item = body["items"][0]
        assert item["last_click_at"] is not None
        last_click = datetime.fromisoformat(item["last_click_at"])
        assert last_click < datetime.now(UTC)

    async def test_end_to_end_from_redirects(
        self, client: Any, admin_headers: dict[str, str]
    ) -> None:
        """create -> redirect x3 -> analytics, with Celery running eagerly."""
        created = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/e2e", "custom_alias": "e2e-link"},
        )
        assert created.status_code == 201

        for _ in range(3):
            assert (await client.get("/e2e-link")).status_code == 301

        body = (await client.get("/api/analytics", headers=admin_headers)).json()

        assert len(body["items"]) == 1
        assert body["items"][0]["short_code"] == "e2e-link"
        assert body["items"][0]["clicks"] == 3
        assert body["items"][0]["long_url"] == "https://example.com/e2e"


# =========================================================================== #
# Caching
# =========================================================================== #
@pytest.mark.integration
class TestAnalyticsCaching:
    async def test_result_is_cached_in_redis(
        self, client: Any, db_session: Any, admin_headers: dict[str, str], redis_client: Any
    ) -> None:
        await _seed(db_session, short_code="cached1", clicks=2)

        await client.get("/api/analytics", headers=admin_headers)

        cached = await redis_client.get("analytics:top_links:24h:10")
        assert cached is not None
        assert "cached1" in cached

    async def test_cache_key_includes_the_parameters(
        self, client: Any, db_session: Any, admin_headers: dict[str, str], redis_client: Any
    ) -> None:
        """A `?limit=1` request must not poison the default view."""
        for index in range(3):
            await _seed(db_session, short_code=f"key{index}", clicks=index + 1)

        await client.get("/api/analytics?limit=1", headers=admin_headers)
        body = (await client.get("/api/analytics", headers=admin_headers)).json()

        assert len(body["items"]) == 3
        assert await redis_client.get("analytics:top_links:24h:1") is not None
        assert await redis_client.get("analytics:top_links:24h:10") is not None

    async def test_corrupt_cache_entry_is_recovered_from(
        self, client: Any, admin_headers: dict[str, str], redis_client: Any
    ) -> None:
        """A stale schema in the cache must self-heal, not 500."""
        await redis_client.set("analytics:top_links:24h:10", "{not valid json")

        response = await client.get("/api/analytics", headers=admin_headers)

        assert response.status_code == 200
        assert response.json()["items"] == []
