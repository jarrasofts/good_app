"""Tests for `GET /{short_code}`.

Covers the three things that make the hot path correct:

1. The redirect itself -- status, `Location`, `Cache-Control`.
2. Cache-aside behaviour -- population, hits, negative caching, and graceful
   degradation when Redis is unavailable.
3. Click-event dispatch -- fire-and-forget semantics, including the guarantee
   that a broker failure never breaks a redirect.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any
from unittest.mock import patch

import pytest

# The event-loop scope is set globally in pyproject.toml
# (`asyncio_default_test_loop_scope = "session"`), so no per-module mark
# is needed -- and a module-level mark would wrongly apply the asyncio
# marker to the synchronous tests in this file too.


@pytest.mark.integration
class TestRedirect:
    async def test_redirects_permanently_to_the_destination(
        self, client: Any, created_link: dict[str, Any]
    ) -> None:
        response = await client.get(f"/{created_link['short_code']}")

        assert response.status_code == 301
        assert response.headers["location"] == "https://example.com/destination"

    async def test_sets_cache_control(
        self, client: Any, created_link: dict[str, Any], settings: Any
    ) -> None:
        """A cacheable 301 is what lets browsers and CDNs absorb repeat traffic."""
        response = await client.get(f"/{created_link['short_code']}")

        cache_control = response.headers["cache-control"]
        assert "public" in cache_control
        assert f"max-age={settings.redirect_cache_max_age_seconds}" in cache_control
        assert "immutable" in cache_control

    async def test_does_not_leak_the_short_url_to_the_destination(
        self, client: Any, created_link: dict[str, Any]
    ) -> None:
        """`Referrer-Policy: no-referrer` -- short URLs can be semi-secret."""
        response = await client.get(f"/{created_link['short_code']}")
        assert response.headers["referrer-policy"] == "no-referrer"

    async def test_head_is_supported(
        self, client: Any, created_link: dict[str, Any]
    ) -> None:
        """HEAD must return the same 301 and headers as GET, with no body.

        FastAPI's APIRoute -- unlike Starlette's plain Route -- does not add
        HEAD to a GET route automatically, so `@router.get` alone answers 405.
        For a link shortener that is a real interoperability failure: link
        validators, crawlers, uptime monitors and the unfurlers behind Slack,
        Discord and iMessage all probe with HEAD, and every one of them would
        report every short link as broken.

        Found by the smoke test against a live deployment, not by any unit test.
        """
        response = await client.head(f"/{created_link['short_code']}")

        assert response.status_code == 301
        assert response.headers["location"] == "https://example.com/destination"
        assert "max-age" in response.headers["cache-control"]
        # HEAD responses carry the headers but never a body.
        assert response.content == b""

    async def test_head_on_an_unknown_code_is_404_not_405(self, client: Any) -> None:
        """The method must be allowed even when the code does not exist --
        otherwise a validator cannot distinguish 'broken link' from
        'this service rejects HEAD'."""
        response = await client.head("/nosuchcodehead")
        assert response.status_code == 404

    async def test_unknown_code_returns_404(self, client: Any) -> None:
        response = await client.get("/doesnotexist")

        assert response.status_code == 404
        body = response.json()
        assert body["code"] == "not_found"
        # The message must not reveal whether the code ever existed.
        assert body["detail"] == "Short link not found."

    @pytest.mark.parametrize(
        "path",
        [
            "/ab",  # shorter than the minimum
            "/has.dot",
            "/has%2Fslash",
            "/" + "a" * 40,  # longer than the maximum
        ],
    )
    async def test_malformed_codes_are_rejected_before_any_lookup(
        self, client: Any, path: str
    ) -> None:
        response = await client.get(path)
        assert response.status_code in {404, 422}

    async def test_catch_all_does_not_shadow_the_api_or_docs(self, client: Any) -> None:
        """Route ordering regression guard.

        If `/{short_code}` were registered before the API router (or without its
        path pattern), these would 404 as "unknown short code".
        """
        assert (await client.get("/openapi.json")).status_code == 200
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/metrics")).status_code == 200
        # `/api/links` exists but only accepts POST -> 405, never 404.
        assert (await client.get("/api/links")).status_code == 405


@pytest.mark.integration
class TestRedirectCaching:
    async def test_populates_the_cache_on_a_database_read(
        self, client: Any, redis_client: Any, created_link: dict[str, Any]
    ) -> None:
        short_code = created_link["short_code"]
        # Creation warms the cache; drop it so this test exercises the miss path.
        await redis_client.delete(f"link:{short_code}")

        response = await client.get(f"/{short_code}")
        assert response.status_code == 301

        assert await redis_client.get(f"link:{short_code}") == "https://example.com/destination"
        ttl = await redis_client.ttl(f"link:{short_code}")
        assert 0 < ttl <= 300

    async def test_second_request_is_served_from_cache(
        self, client: Any, created_link: dict[str, Any], mocker: Any
    ) -> None:
        """The cached path must not issue a SELECT.

        Asserted by spying on the service's private DB fetch: if it is called
        during the second request, cache-aside is broken.
        """
        from app.services.link_service import LinkService

        short_code = created_link["short_code"]
        await client.get(f"/{short_code}")  # warm

        spy = mocker.spy(LinkService, "_fetch_link")
        response = await client.get(f"/{short_code}")

        assert response.status_code == 301
        assert spy.call_count == 0

    async def test_negative_caching_absorbs_scans(self, client: Any, redis_client: Any) -> None:
        """A miss is cached too, so short-code scanners cannot hammer PostgreSQL."""
        response = await client.get("/scanner01")
        assert response.status_code == 404

        cached = await redis_client.get("link:scanner01")
        assert cached == "\x00__miss__"

        ttl = await redis_client.ttl("link:scanner01")
        # Short TTL: the alias may legitimately be claimed a moment later.
        assert 0 < ttl <= 10

    async def test_serves_the_negative_cache_without_a_database_read(
        self, client: Any, mocker: Any
    ) -> None:
        from app.services.link_service import LinkService

        await client.get("/scanner02")  # populates the negative entry
        spy = mocker.spy(LinkService, "_fetch_link")

        response = await client.get("/scanner02")

        assert response.status_code == 404
        assert spy.call_count == 0

    async def test_redirect_still_works_when_redis_is_down(
        self, client: Any, created_link: dict[str, Any]
    ) -> None:
        """Redis is an optimisation, never a dependency of correctness."""
        from redis.exceptions import ConnectionError as RedisConnectionError

        short_code = created_link["short_code"]

        with (
            patch("redis.asyncio.Redis.get", side_effect=RedisConnectionError("down")),
            patch("redis.asyncio.Redis.set", side_effect=RedisConnectionError("down")),
        ):
            response = await client.get(f"/{short_code}")

        assert response.status_code == 301
        assert response.headers["location"] == "https://example.com/destination"


@pytest.mark.integration
class TestClickEventDispatch:
    async def test_dispatches_a_click_event(
        self, client: Any, created_link: dict[str, Any], mocker: Any
    ) -> None:
        from app.core.celery_app import log_click_event

        delay = mocker.patch.object(log_click_event, "delay")

        await client.get(
            f"/{created_link['short_code']}",
            headers={"Referer": "https://news.example.com/story", "User-Agent": "pytest/1.0"},
        )

        delay.assert_called_once()
        args = delay.call_args.args
        assert args[0] == created_link["short_code"]
        assert args[2] == "https://news.example.com/story"
        assert args[3] == "pytest/1.0"
        # The raw IP is never in the payload -- only a salted digest.
        assert args[4] is not None and len(args[4]) == 32

    async def test_click_event_reaches_the_database(
        self, client: Any, db_session: Any, created_link: dict[str, Any]
    ) -> None:
        """End-to-end with Celery in eager mode: redirect -> task -> row."""
        from sqlalchemy import select

        from app.db.models import ClickEvent

        await client.get(f"/{created_link['short_code']}")

        events = (
            (
                await db_session.execute(
                    select(ClickEvent).where(ClickEvent.short_code == created_link["short_code"])
                )
            )
            .scalars()
            .all()
        )

        assert len(events) == 1
        assert events[0].occurred_at is not None
        # Timestamps are timezone-aware; naive values corrupt the 24h window.
        assert events[0].occurred_at.tzinfo is not None

    async def test_broker_failure_does_not_break_the_redirect(
        self, client: Any, created_link: dict[str, Any], mocker: Any
    ) -> None:
        """The single most important resilience property of the hot path."""
        from app.core.celery_app import log_click_event

        mocker.patch.object(log_click_event, "delay", side_effect=OSError("broker unreachable"))

        response = await client.get(f"/{created_link['short_code']}")

        assert response.status_code == 301
        assert response.headers["location"] == "https://example.com/destination"

    async def test_no_click_event_for_an_unknown_code(self, client: Any, db_session: Any) -> None:
        from sqlalchemy import func, select

        from app.db.models import ClickEvent

        await client.get("/nosuchcode")

        count = (await db_session.execute(select(func.count(ClickEvent.id)))).scalar_one()
        assert count == 0


@pytest.mark.integration
class TestClickEventWorkerTasks:
    """The worker side of the pipeline, exercised directly.

    These run the task bodies rather than the endpoint, because the interesting
    behaviour -- timestamp normalisation, truncation of attacker-controlled
    strings, tolerance of a deleted link -- is invisible from the HTTP layer.
    """

    async def test_persists_a_single_event(
        self, client: Any, db_session: Any, created_link: dict[str, Any]
    ) -> None:
        from datetime import datetime

        from sqlalchemy import select

        from app.core.celery_app import log_click_event
        from app.db.models import ClickEvent

        occurred = datetime(2026, 7, 25, 10, 0, tzinfo=UTC)
        result = log_click_event.apply(
            args=(
                created_link["short_code"],
                occurred.isoformat(),
                "https://news.example.com",
                "pytest/1.0",
                "a" * 32,
            )
        ).get()

        assert result["status"] == "ok"

        event = (
            await db_session.execute(
                select(ClickEvent).where(ClickEvent.short_code == created_link["short_code"])
            )
        ).scalar_one()
        assert event.referrer == "https://news.example.com"
        assert event.user_agent == "pytest/1.0"
        assert event.occurred_at == occurred

    async def test_an_unknown_link_is_not_an_error(self, db_session: Any) -> None:
        """The link may have been deleted between the redirect and the task.

        Retrying forever would poison the queue, so this must be terminal.
        """
        from datetime import datetime

        from app.core.celery_app import log_click_event

        result = log_click_event.apply(
            args=("gonelink", datetime.now(UTC).isoformat(), None, None, None)
        ).get()

        assert result["status"] == "unknown_link"

    async def test_a_malformed_timestamp_falls_back_to_now(
        self, db_session: Any, created_link: dict[str, Any]
    ) -> None:
        """A naive or unparseable timestamp must never produce a NULL column or
        a value silently reinterpreted in the server's timezone."""
        from sqlalchemy import select

        from app.core.celery_app import log_click_event
        from app.db.models import ClickEvent

        log_click_event.apply(
            args=(created_link["short_code"], "not-a-timestamp", None, None, None)
        ).get()

        event = (
            await db_session.execute(
                select(ClickEvent).where(ClickEvent.short_code == created_link["short_code"])
            )
        ).scalar_one()
        assert event.occurred_at is not None
        assert event.occurred_at.tzinfo is not None

    async def test_a_naive_timestamp_is_treated_as_utc(
        self, db_session: Any, created_link: dict[str, Any]
    ) -> None:
        """A naive datetime in a TIMESTAMPTZ column is a classic off-by-hours
        analytics bug."""
        from sqlalchemy import select

        from app.core.celery_app import log_click_event
        from app.db.models import ClickEvent

        log_click_event.apply(
            args=(created_link["short_code"], "2026-07-25T10:00:00", None, None, None)
        ).get()

        event = (
            await db_session.execute(
                select(ClickEvent).where(ClickEvent.short_code == created_link["short_code"])
            )
        ).scalar_one()
        assert event.occurred_at.hour == 10
        assert event.occurred_at.utcoffset().total_seconds() == 0

    async def test_attacker_controlled_strings_are_truncated(
        self, db_session: Any, created_link: dict[str, Any]
    ) -> None:
        """Referrer and User-Agent are unbounded, attacker-supplied input."""
        from datetime import datetime

        from sqlalchemy import select

        from app.core.celery_app import log_click_event
        from app.db.models import ClickEvent

        log_click_event.apply(
            args=(
                created_link["short_code"],
                datetime.now(UTC).isoformat(),
                "https://evil.example.com/" + "a" * 10_000,
                "b" * 10_000,
                None,
            )
        ).get()

        event = (
            await db_session.execute(
                select(ClickEvent).where(ClickEvent.short_code == created_link["short_code"])
            )
        ).scalar_one()
        assert len(event.referrer) == 2048
        assert len(event.user_agent) == 512

    async def test_the_batch_task_inserts_many_events_at_once(
        self, db_session: Any, created_link: dict[str, Any]
    ) -> None:
        """The high-volume path: one multi-row INSERT instead of N tasks."""
        from datetime import datetime

        from sqlalchemy import func, select

        from app.core.celery_app import log_click_events_batch
        from app.db.models import ClickEvent

        now = datetime.now(UTC).isoformat()
        events = [
            {"short_code": created_link["short_code"], "occurred_at": now, "user_agent": "batch"}
            for _ in range(25)
        ]
        # One event for a link that no longer exists: it must be skipped, not
        # fail the whole batch.
        events.append({"short_code": "gonelink", "occurred_at": now})

        result = log_click_events_batch.apply(args=(events,)).get()

        assert result["inserted"] == 25
        assert result["skipped"] == 1

        count = (await db_session.execute(select(func.count(ClickEvent.id)))).scalar_one()
        assert count == 25

    async def test_the_batch_task_handles_an_empty_list(self) -> None:
        from app.core.celery_app import log_click_events_batch

        assert log_click_events_batch.apply(args=([],)).get() == {"status": "ok", "inserted": 0}
