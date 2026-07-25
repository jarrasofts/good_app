"""Tests for `POST /api/links` and the link service.

Split into two halves:

* **Unit** -- the sanitiser and code generator, with no I/O at all. These run
  everywhere, including on a machine without Docker.
* **Integration** -- the endpoint against real PostgreSQL and Redis.
"""

from __future__ import annotations

import secrets
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.security import (
    BASE62_ALPHABET,
    AliasValidationError,
    UrlValidationError,
    generate_short_code,
    sanitize_alias,
    validate_target_url,
)

# The event-loop scope is set globally in pyproject.toml
# (`asyncio_default_test_loop_scope = "session"`), so no per-module mark
# is needed -- and a module-level mark would wrongly apply the asyncio
# marker to the synchronous tests in this file too.


# =========================================================================== #
# Unit: alias sanitisation
# =========================================================================== #
class TestSanitizeAlias:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("summer-sale", "summer-sale"),
            ("  padded  ", "padded"),
            ("MixedCase123", "MixedCase123"),
            ("a1b", "a1b"),
            ("<b>promo</b>", "promo"),  # tags stripped, remainder is valid
            ("promo&amp;", "promo"),  # entity stripped
        ],
    )
    def test_accepts_and_normalises_valid_aliases(self, raw: str, expected: str) -> None:
        assert sanitize_alias(raw, max_length=20) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "ab",  # shorter than the 3-character minimum
            "a" * 20,  # spec says "less than 20 characters"
            "has space",
            "has_underscore",
            "has.dot",
            "has/slash",
            "../etc/passwd",
            "emoji-🎉",
            "-leading",
            "trailing-",
            "double--hyphen",
            "%2e%2e",
            "api",  # reserved
            "ADMIN",  # reserved, case-insensitively
            "metrics",
        ],
    )
    def test_rejects_invalid_aliases(self, raw: str) -> None:
        with pytest.raises(AliasValidationError):
            sanitize_alias(raw, max_length=20)

    @pytest.mark.parametrize(
        "payload",
        [
            "<script>alert(1)</script>",
            "<img src=x onerror=alert(1)>",
            "javascript:alert(1)",
            "'\"><svg/onload=alert(1)>",
            "abc\r\nSet-Cookie: admin=1",  # header/log injection
            "abc\x00def",  # null byte
        ],
    )
    def test_rejects_xss_and_injection_payloads(self, payload: str) -> None:
        """No XSS payload may ever survive sanitisation.

        Either it is rejected outright, or it is reduced to something that
        matches the strict allowlist -- in which case it is, by construction,
        inert (letters, digits and hyphens cannot form a tag, a scheme or a
        header separator).
        """
        try:
            result = sanitize_alias(payload, max_length=20)
        except AliasValidationError:
            return
        assert all(char.isalnum() or char == "-" for char in result), result

    def test_reserved_aliases_cannot_shadow_routes(self) -> None:
        for reserved in ("api", "docs", "metrics", "health", "analytics"):
            with pytest.raises(AliasValidationError, match="reserved"):
                sanitize_alias(reserved, max_length=20)


# =========================================================================== #
# Unit: short code generation
# =========================================================================== #
class TestGenerateShortCode:
    def test_length_and_alphabet(self) -> None:
        code = generate_short_code(7)
        assert len(code) == 7
        assert all(char in BASE62_ALPHABET for char in code)

    def test_codes_are_unique_in_practice(self) -> None:
        """10k draws from a 62^7 keyspace must not collide."""
        codes = {generate_short_code(7) for _ in range(10_000)}
        assert len(codes) == 10_000

    def test_uses_a_cryptographic_source(self, mocker: Any) -> None:
        """Guard against a refactor swapping `secrets` for `random`.

        Predictable codes would let anyone enumerate every link ever created.
        """
        spy = mocker.spy(secrets, "choice")
        generate_short_code(5)
        assert spy.call_count == 5


# =========================================================================== #
# Unit: destination URL policy
# =========================================================================== #
class TestValidateTargetUrl:
    def test_accepts_public_https_url(self, settings: Any) -> None:
        url = "https://example.com/path?a=b"
        assert validate_target_url(url, settings) == url

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://example.com/file",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
        ],
    )
    def test_rejects_non_http_schemes(self, url: str, settings: Any) -> None:
        with pytest.raises(UrlValidationError):
            validate_target_url(url, settings)

    def test_rejects_embedded_credentials(self, settings: Any) -> None:
        with pytest.raises(UrlValidationError, match="credentials"):
            validate_target_url("https://trusted.example.com@evil.tld/", settings)

    def test_rejects_overlong_urls(self, settings: Any) -> None:
        with pytest.raises(UrlValidationError, match="maximum length"):
            validate_target_url("https://example.com/" + "a" * 4000, settings)

    def test_blocks_private_targets_when_enabled(self, settings: Any) -> None:
        """SSRF guard: with the policy on, internal addresses are refused."""
        hardened = settings.model_copy(update={"block_private_url_targets": True})
        for url in (
            "http://127.0.0.1:8000/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
            "http://localhost:5432/",
        ):
            with pytest.raises(UrlValidationError, match="private or loopback"):
                validate_target_url(url, hardened)


# =========================================================================== #
# Unit: service layer with mocked collaborators
# =========================================================================== #
class TestLinkServiceUnit:
    async def test_resolve_returns_cache_hit_without_touching_the_database(self) -> None:
        """A cache hit must not issue a single SQL statement."""
        from app.core.config import get_settings
        from app.services.link_service import LinkService

        session = MagicMock()
        session.execute = AsyncMock()
        cache = MagicMock()
        cache.get = AsyncMock(return_value="https://example.com/cached")
        cache.set = AsyncMock()

        service = LinkService(session=session, cache=cache, settings=get_settings())
        result = await service.resolve("abc123")

        assert result.long_url == "https://example.com/cached"
        assert result.source == "cache"
        session.execute.assert_not_called()

    async def test_resolve_survives_a_redis_outage(self) -> None:
        """Cache errors must degrade to a database read, not to a 500."""
        from redis.exceptions import ConnectionError as RedisConnectionError

        from app.core.config import get_settings
        from app.services.link_service import LinkService

        cache = MagicMock()
        cache.get = AsyncMock(side_effect=RedisConnectionError("redis is down"))
        cache.set = AsyncMock(side_effect=RedisConnectionError("redis is down"))

        session = MagicMock()
        result_proxy = MagicMock()
        result_proxy.scalar_one_or_none.return_value = None
        session.execute = AsyncMock(return_value=result_proxy)

        service = LinkService(session=session, cache=cache, settings=get_settings())
        result = await service.resolve("abc123")

        assert result.found is False
        session.execute.assert_awaited_once()

    async def test_build_short_url_uses_the_public_base_url(self, settings: Any) -> None:
        from app.services.link_service import LinkService

        service = LinkService(session=MagicMock(), cache=None, settings=settings)
        assert service.build_short_url("abc1234") == f"{settings.public_base_url}/abc1234"


# =========================================================================== #
# Integration: POST /api/links
# =========================================================================== #
@pytest.mark.integration
class TestCreateLinkEndpoint:
    async def test_creates_link_with_generated_code(self, client: Any, settings: Any) -> None:
        response = await client.post(
            "/api/links", json={"long_url": "https://example.com/a/very/long/path?x=1"}
        )

        assert response.status_code == 201
        body = response.json()
        assert len(body["short_code"]) == settings.short_code_length
        assert body["short_url"] == f"{settings.public_base_url}/{body['short_code']}"
        assert body["long_url"] == "https://example.com/a/very/long/path?x=1"
        assert body["is_custom"] is False
        assert body["created_at"]
        # 201 responses point at the created resource.
        assert response.headers["location"] == body["short_url"]
        assert response.headers["cache-control"] == "no-store"

    async def test_creates_link_with_custom_alias(self, client: Any) -> None:
        response = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/promo", "custom_alias": "summer-sale"},
        )

        assert response.status_code == 201
        body = response.json()
        assert body["short_code"] == "summer-sale"
        assert body["is_custom"] is True

    async def test_duplicate_alias_returns_409(self, client: Any) -> None:
        payload = {"long_url": "https://example.com/first", "custom_alias": "taken-alias"}
        first = await client.post("/api/links", json=payload)
        assert first.status_code == 201

        second = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/second", "custom_alias": "taken-alias"},
        )
        assert second.status_code == 409
        body = second.json()
        assert body["code"] == "alias_taken"
        # The error envelope always carries the correlation id.
        assert body["request_id"]

    @pytest.mark.parametrize(
        "payload,expected_status",
        [
            ({"long_url": "not-a-url"}, 422),
            ({"long_url": "ftp://example.com/x"}, 422),
            ({"long_url": "javascript:alert(1)"}, 422),
            ({}, 422),
            ({"long_url": "https://example.com", "custom_alias": "has space"}, 422),
            ({"long_url": "https://example.com", "custom_alias": "a" * 25}, 422),
            ({"long_url": "https://example.com", "custom_alias": "api"}, 422),
            # extra="forbid": an unknown field is a client bug, not a silent no-op.
            ({"long_url": "https://example.com", "unexpected": "field"}, 422),
        ],
    )
    async def test_rejects_invalid_payloads(
        self, client: Any, payload: dict[str, Any], expected_status: int
    ) -> None:
        response = await client.post("/api/links", json=payload)
        assert response.status_code == expected_status
        assert response.json()["code"] in {"validation_error", "invalid_url", "invalid_alias"}

    async def test_validation_errors_name_the_offending_field(self, client: Any) -> None:
        response = await client.post("/api/links", json={"long_url": "nope"})
        body = response.json()
        assert body["code"] == "validation_error"
        assert any(error["field"] == "long_url" for error in body["errors"])

    async def test_xss_payload_in_alias_is_rejected(self, client: Any) -> None:
        response = await client.post(
            "/api/links",
            json={
                "long_url": "https://example.com/x",
                "custom_alias": "<script>alert(1)</script>",
            },
        )
        assert response.status_code == 422
        # And nothing resembling the payload is echoed back into the response.
        assert "<script>" not in response.text

    async def test_refuses_to_shorten_its_own_short_links(self, client: Any, settings: Any) -> None:
        response = await client.post(
            "/api/links", json={"long_url": f"{settings.public_base_url}/abc1234"}
        )
        assert response.status_code == 422
        assert response.json()["code"] == "invalid_url"

    async def test_new_link_is_written_through_to_the_cache(
        self, client: Any, redis_client: Any
    ) -> None:
        """Creation warms the cache, so the first click is already a hit."""
        response = await client.post("/api/links", json={"long_url": "https://example.com/warm"})
        short_code = response.json()["short_code"]

        cached = await redis_client.get(f"link:{short_code}")
        assert cached == "https://example.com/warm"

    async def test_persists_to_the_database(self, client: Any, db_session: Any) -> None:
        from sqlalchemy import select

        from app.db.models import Link

        response = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/persisted", "custom_alias": "persisted"},
        )
        assert response.status_code == 201

        link = (
            await db_session.execute(select(Link).where(Link.short_code == "persisted"))
        ).scalar_one()
        assert link.long_url == "https://example.com/persisted"
        assert link.is_custom is True
        # The creator's IP is stored only as a salted digest.
        assert link.created_by_ip_hash is not None
        assert len(link.created_by_ip_hash) == 32

    async def test_concurrent_alias_claims_produce_exactly_one_winner(self, client: Any) -> None:
        """The unique index -- not a read-then-write check -- arbitrates races."""
        import asyncio

        payload = {"long_url": "https://example.com/race", "custom_alias": "race-me"}
        responses = await asyncio.gather(
            *(client.post("/api/links", json=payload) for _ in range(4))
        )

        statuses = sorted(response.status_code for response in responses)
        assert statuses.count(201) == 1
        assert statuses.count(409) == 3

    async def test_response_carries_security_headers(self, client: Any) -> None:
        response = await client.post("/api/links", json={"long_url": "https://example.com/h"})
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert response.headers["x-request-id"]
