"""Authentication, input sanitisation and privacy helpers.

Everything here is deliberately dependency-light and pure, which makes it
trivially unit-testable: the sanitiser is the single most security-relevant
function in the codebase and it must be provable in isolation.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import string
from typing import Final
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyHeader

from app.core.config import Settings, get_settings, is_private_host

# --------------------------------------------------------------------------- #
# Short codes
# --------------------------------------------------------------------------- #

# base62. No ambiguity-stripping (0/O, 1/l) because codes are copy/pasted rather
# than transcribed by hand, and a full alphabet maximises entropy per character.
BASE62_ALPHABET: Final[str] = string.ascii_letters + string.digits

# Paths the router (or a future router) owns. A user must never be able to claim
# an alias that shadows a real route -- `/api`, `/metrics`, `/docs`, ...
RESERVED_ALIASES: Final[frozenset[str]] = frozenset(
    {
        "api",
        "admin",
        "analytics",
        "assets",
        "static",
        "docs",
        "redoc",
        "openapi",
        "openapi.json",
        "health",
        "healthz",
        "livez",
        "readyz",
        "metrics",
        "favicon.ico",
        "robots.txt",
        "sitemap.xml",
        "login",
        "logout",
        "signup",
        "register",
        "account",
        "settings",
        "support",
        "about",
        "terms",
        "privacy",
        "status",
        "www",
        "app",
        "new",
        "null",
        "undefined",
    }
)

# The *only* alias shape we accept. Anchored, no dot, no slash, no percent -- so
# path traversal, protocol-relative URLs and HTML injection are all impossible
# by construction.
ALIAS_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z0-9-]+$")

# Matches anything that looks like a tag, an HTML entity or a control char.
_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]*>")
_ENTITY_RE: Final[re.Pattern[str]] = re.compile(r"&[#a-zA-Z0-9]+;")
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")

MIN_ALIAS_LENGTH: Final[int] = 3


class AliasValidationError(ValueError):
    """Raised when a user-supplied alias cannot be made safe."""


def generate_short_code(length: int) -> str:
    """Generate a cryptographically random base62 short code.

    `secrets.choice` (CSPRNG) rather than `random.choice`: predictable short
    codes would let an attacker enumerate every link ever created, including
    links people assume are unlisted.
    """
    return "".join(secrets.choice(BASE62_ALPHABET) for _ in range(length))


def sanitize_alias(raw: str, *, max_length: int) -> str:
    """Normalise and validate a user-supplied custom alias.

    Order matters -- strip first, then validate:

    1. Trim whitespace and strip anything tag-like or entity-like. This is
       belt-and-braces: the allowlist in step 3 already makes XSS impossible,
       but stripping first means an input like ``"<b>promo</b>"`` becomes the
       usable ``"promo"`` instead of being rejected outright.
    2. Remove control characters (which can smuggle newlines into logs/headers).
    3. Enforce the strict ``^[a-zA-Z0-9-]+$`` allowlist. **This** is the actual
       security control; the steps above are ergonomics.
    4. Reject reserved words, leading/trailing hyphens and length violations.

    Raises:
        AliasValidationError: with a message safe to return to the client.
    """
    if raw is None:  # pragma: no cover - guarded by Pydantic
        raise AliasValidationError("Alias must be a string.")

    candidate = raw.strip()
    candidate = _TAG_RE.sub("", candidate)
    candidate = _ENTITY_RE.sub("", candidate)
    candidate = _CONTROL_RE.sub("", candidate)
    candidate = candidate.strip()

    if not candidate:
        raise AliasValidationError("Alias must not be empty.")
    if len(candidate) < MIN_ALIAS_LENGTH:
        raise AliasValidationError(f"Alias must be at least {MIN_ALIAS_LENGTH} characters.")
    if len(candidate) >= max_length:
        raise AliasValidationError(f"Alias must be shorter than {max_length} characters.")
    if not ALIAS_PATTERN.fullmatch(candidate):
        raise AliasValidationError("Alias may only contain letters, digits and hyphens.")
    if candidate.startswith("-") or candidate.endswith("-"):
        raise AliasValidationError("Alias must not start or end with a hyphen.")
    if "--" in candidate:
        # Blocks the IDN/punycode-lookalike trick (`xn--`) and generally keeps
        # aliases readable.
        raise AliasValidationError("Alias must not contain consecutive hyphens.")
    if candidate.lower() in RESERVED_ALIASES:
        raise AliasValidationError(f"'{candidate}' is a reserved alias.")

    return candidate


# --------------------------------------------------------------------------- #
# Target URL validation (SSRF / open-redirect hardening)
# --------------------------------------------------------------------------- #


class UrlValidationError(ValueError):
    """Raised when a submitted long URL is structurally or politically invalid."""


def validate_target_url(url: str, settings: Settings) -> str:
    """Validate the destination URL beyond what Pydantic's `AnyHttpUrl` checks.

    Pydantic guarantees a syntactically valid http/https URL. What it cannot know
    is that a *public* URL shortener must not become an SSRF proxy into the
    cluster's private network, nor exceed the column width.
    """
    if len(url) > settings.long_url_max_length:
        raise UrlValidationError(
            f"URL exceeds the maximum length of {settings.long_url_max_length} characters."
        )

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        # Blocks javascript:, data:, file: and friends -- the classic stored-XSS
        # and local-file-read vectors for a redirect service.
        raise UrlValidationError("Only http and https URLs can be shortened.")
    if not parsed.hostname:
        raise UrlValidationError("URL must contain a hostname.")
    if "@" in parsed.netloc:
        # `https://trusted.example.com@evil.tld` renders as trusted in many UIs.
        raise UrlValidationError("URLs must not embed credentials.")

    if settings.block_private_url_targets and is_private_host(
        parsed.hostname, resolve=settings.resolve_url_targets
    ):
        raise UrlValidationError("URLs pointing to private or loopback addresses are not allowed.")

    return url


# --------------------------------------------------------------------------- #
# Privacy
# --------------------------------------------------------------------------- #


def hash_ip(ip: str | None, salt: str) -> str | None:
    """Return a salted, non-reversible digest of a client IP.

    We want "how many distinct visitors" without holding personal data. A keyed
    BLAKE2b digest gives us that: stable per (ip, salt) so counting works,
    useless to an attacker who dumps the table, and rotating the salt
    retroactively anonymises history.
    """
    if not ip:
        return None
    digest = hashlib.blake2b(ip.encode("utf-8"), key=salt.encode("utf-8"), digest_size=16)
    return digest.hexdigest()


def client_ip_from_request(request: Request, trusted_hops: int) -> str:
    """Resolve the real client IP, honouring only *trusted* proxy hops.

    `X-Forwarded-For` is client-controllable. If we blindly took the left-most
    entry, any caller could spoof it and bypass rate limiting. Instead we count
    `trusted_hops` entries from the right (the ones our own infrastructure
    appended) and use that one.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and trusted_hops > 0:
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if parts:
            index = max(0, len(parts) - trusted_hops)
            return parts[index]

    real_ip = request.headers.get("x-real-ip")
    if real_ip and trusted_hops > 0:
        return real_ip.strip()

    if request.client is not None:
        return request.client.host
    return "unknown"


# --------------------------------------------------------------------------- #
# Admin API key auth
# --------------------------------------------------------------------------- #

# `auto_error=False` so we can emit our own JSON error body (and a
# `WWW-Authenticate`-style hint) instead of FastAPI's terse default.
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, scheme_name="AdminApiKey")


async def require_api_key(
    api_key: str | None = Depends(api_key_header),
    settings: Settings = Depends(get_settings),
) -> str:
    """FastAPI dependency enforcing the static admin API key.

    A static key is intentionally simple -- this app has exactly one privileged
    consumer (the analytics dashboard). The important details are:

    * `hmac.compare_digest` -- constant-time comparison, so response timing does
      not leak how many leading characters were correct.
    * 401 (not 403) for both missing and wrong keys, with an identical body, so
      the endpoint does not confirm whether a key exists.
    * The key never appears in a log line (see `censor_sensitive_values`).

    A real multi-tenant deployment would swap this for OIDC/JWT; the dependency
    signature stays the same, which is the point of injecting it.
    """
    expected = settings.admin_api_key.get_secret_value()

    # Compare as bytes: `compare_digest` raises TypeError on non-ASCII `str`
    # inputs, and a non-ASCII header would otherwise 500 instead of 401.
    if not api_key or not hmac.compare_digest(api_key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key.",
            headers={"WWW-Authenticate": 'ApiKey realm="analytics"'},
        )
    return api_key
