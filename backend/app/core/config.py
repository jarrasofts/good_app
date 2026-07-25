"""Typed, validated application configuration.

Why a Settings object instead of scattered `os.getenv` calls?

* **Fail fast.** A missing or malformed variable blows up at import time with a
  precise error, not at 3am on the hot path.
* **Single source of truth.** Every knob is documented in one file, which is
  also what generates `.env.example` and the Helm ConfigMap keys.
* **Type safety.** `mypy --strict` can then reason about config values.

All values come from the environment (12-factor). Secrets are never defaulted to
anything usable in production -- see `_validate_production_hardening`.
"""

from __future__ import annotations

import ipaddress
import socket
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, computed_field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "development", "staging", "production"]

# A deliberately obvious placeholder. If this value survives to production the
# application refuses to boot (see the model validator at the bottom).
INSECURE_PLACEHOLDER_API_KEY = "change-me-in-production"


class Settings(BaseSettings):
    """Runtime configuration, loaded from environment variables / `.env`."""

    model_config = SettingsConfigDict(
        # `.env` is only used for local development; in Kubernetes the values
        # arrive as real environment variables from a ConfigMap + Secret.
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        # Unknown variables are ignored rather than fatal: the container also
        # receives Kubernetes service-discovery vars we do not care about.
        extra="ignore",
    )

    # ------------------------------------------------------------------ app --
    app_name: str = "urlshortener"
    app_version: str = "1.0.0"
    environment: Environment = "local"
    debug: bool = False

    # Public origin used to build the short URL returned to clients. In
    # production this is the CDN/ingress hostname, not the pod address.
    base_url: str = "http://localhost:8080"

    api_prefix: str = "/api"

    # --------------------------------------------------------------- server --
    host: str = "0.0.0.0"
    port: int = 8000
    # Number of uvicorn workers. Keep at 1 in Kubernetes: the scheduler is a
    # better process manager than uvicorn, and one process per pod keeps the
    # Prometheus client registry simple (no multiprocess mode required).
    web_concurrency: int = Field(default=1, ge=1, le=32)

    # ------------------------------------------------------------- database --
    database_url: str = "postgresql+asyncpg://urlshortener:urlshortener@localhost:5432/urlshortener"
    database_pool_size: int = Field(default=10, ge=1, le=100)
    database_max_overflow: int = Field(default=10, ge=0, le=100)
    database_pool_recycle_seconds: int = Field(default=1800, ge=60)
    database_pool_timeout_seconds: int = Field(default=10, ge=1)
    database_echo: bool = False
    # Statement timeout guards against a runaway analytics query pinning a
    # connection forever. Enforced server-side by PostgreSQL.
    database_statement_timeout_ms: int = Field(default=5_000, ge=100)

    # ---------------------------------------------------------------- redis --
    redis_url: str = "redis://localhost:6379/0"
    redis_max_connections: int = Field(default=50, ge=1)
    redis_socket_timeout_seconds: float = Field(default=1.0, gt=0)
    redis_socket_connect_timeout_seconds: float = Field(default=1.0, gt=0)

    # Cache-aside TTLs. Short links are effectively immutable, so a long TTL is
    # safe; the negative TTL is much shorter because a 404 today may be a 301
    # tomorrow (someone can claim the alias).
    cache_ttl_seconds: int = Field(default=3600, ge=1)
    negative_cache_ttl_seconds: int = Field(default=30, ge=1)

    # --------------------------------------------------------------- celery --
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"
    celery_task_queue: str = "clicks"
    celery_task_soft_time_limit: int = Field(default=25, ge=1)
    celery_task_time_limit: int = Field(default=30, ge=2)
    # Eager mode executes tasks inline (no broker). Used by the test-suite so
    # integration tests can assert on the *effect* of a task, not just dispatch.
    celery_task_always_eager: bool = False

    # ------------------------------------------------------------- security --
    admin_api_key: SecretStr = SecretStr(INSECURE_PLACEHOLDER_API_KEY)

    # Comma-separated list. Declared as `str` (not `list[str]`) on purpose:
    # pydantic-settings tries to JSON-decode complex types straight from the
    # environment, which makes the friendlier `a,b` syntax fail. We parse it
    # ourselves in `cors_origin_list`.
    cors_origins: str = "http://localhost:5173,http://localhost:8080"
    cors_allow_credentials: bool = False

    # Number of *trusted* reverse proxies in front of the app. Only that many
    # right-most entries of `X-Forwarded-For` are trusted, which stops a client
    # from spoofing its IP to escape rate limiting.
    trusted_proxy_hops: int = Field(default=1, ge=0, le=10)

    # HSTS is only meaningful over TLS and can lock you out of a plain-HTTP dev
    # setup, so it is opt-in and enabled by the staging/production values files.
    hsts_enabled: bool = False
    hsts_max_age_seconds: int = Field(default=31_536_000, ge=0)

    # Refuse to shorten URLs pointing at loopback/link-local/private ranges.
    # A URL shortener is otherwise a very convenient SSRF pivot for attacking
    # internal services ("shorten http://169.254.169.254/latest/meta-data/").
    block_private_url_targets: bool = False
    # DNS resolution of the target host makes the check much stronger but adds
    # latency and a hard dependency on DNS during link creation.
    resolve_url_targets: bool = False

    # ---------------------------------------------------------- rate limits --
    rate_limit_enabled: bool = True
    rate_limit_requests: int = Field(default=100, ge=1)
    rate_limit_window_seconds: int = Field(default=60, ge=1)
    # Link creation is far more expensive (DB write) than a cached redirect, so
    # it gets its own, much tighter bucket.
    rate_limit_write_requests: int = Field(default=10, ge=1)
    rate_limit_write_window_seconds: int = Field(default=60, ge=1)

    # ----------------------------------------------------------- short code --
    # 7 base62 characters = 62^7 ~= 3.5e12 combinations. With 1e9 links stored
    # the probability of a collision on any single attempt is ~0.03%, and we
    # retry on the unique-constraint violation anyway.
    short_code_length: int = Field(default=7, ge=4, le=16)
    short_code_max_attempts: int = Field(default=5, ge=1, le=20)
    custom_alias_max_length: int = Field(default=20, ge=3)
    long_url_max_length: int = Field(default=2048, ge=16)

    # Browsers cache 301s aggressively and for a long time. We still send an
    # explicit max-age so intermediary caches have a bounded lifetime.
    redirect_cache_max_age_seconds: int = Field(default=300, ge=0)

    # ---------------------------------------------------------- analytics ----
    analytics_window_hours: int = Field(default=24, ge=1, le=24 * 30)
    analytics_top_n: int = Field(default=10, ge=1, le=100)
    # Client IPs are hashed with this salt before storage: we keep the ability
    # to count unique visitors without storing personal data (GDPR-friendly).
    ip_hash_salt: SecretStr = SecretStr("rotate-me")

    # ------------------------------------------------------------- logging ---
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # JSON in every environment except local, where a human-readable console
    # renderer is far easier to work with.
    log_json: bool = True

    # ----------------------------------------------------------- telemetry ---
    metrics_enabled: bool = True
    otel_enabled: bool = False
    otel_service_name: str = "urlshortener-api"
    otel_exporter_otlp_endpoint: str = "http://otel-collector:4318"
    otel_console_export: bool = False
    # Head-based sampling. 1.0 for dev, ~0.05-0.1 for high-traffic production.
    otel_traces_sampler_ratio: float = Field(default=1.0, ge=0.0, le=1.0)

    # =====================================================================
    # Derived values
    # =====================================================================
    @computed_field  # type: ignore[prop-decorator]
    @property
    def cors_origin_list(self) -> list[str]:
        """CORS origins as a list, with empty entries stripped."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def sync_database_url(self) -> str:
        """Blocking DSN for the Celery worker and Alembic.

        Celery's pre-fork pool is synchronous; spinning up an event loop per
        task just to insert one row costs more than it saves.
        """
        return self.database_url.replace("+asyncpg", "+psycopg2")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_testing(self) -> bool:
        return self.environment == "test"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def public_base_url(self) -> str:
        """`base_url` without a trailing slash so we can concatenate safely."""
        return self.base_url.rstrip("/")

    # =====================================================================
    # Validation
    # =====================================================================
    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError(
                "DATABASE_URL must use the async driver, e.g. "
                "postgresql+asyncpg://user:pass@host:5432/db"
            )
        return value

    @field_validator("redis_url", "celery_broker_url", "celery_result_backend")
    @classmethod
    def _validate_redis_url(cls, value: str) -> str:
        if not value.startswith(("redis://", "rediss://", "unix://")):
            raise ValueError("Redis URLs must start with redis://, rediss:// or unix://")
        return value

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("BASE_URL must be an absolute http(s) URL, e.g. https://sho.rt")
        return value

    @model_validator(mode="after")
    def _validate_consistency(self) -> Settings:
        if self.celery_task_time_limit <= self.celery_task_soft_time_limit:
            raise ValueError(
                "CELERY_TASK_TIME_LIMIT must be greater than CELERY_TASK_SOFT_TIME_LIMIT "
                "so tasks get a chance to clean up before being killed."
            )
        return self

    @model_validator(mode="after")
    def _validate_production_hardening(self) -> Settings:
        """Refuse to start an unsafe production configuration.

        This is the single most valuable validator in the file: it converts a
        silent security incident into a loud, immediate crash-loop.
        """
        if not self.is_production:
            return self

        problems: list[str] = []
        secret = self.admin_api_key.get_secret_value()

        if secret == INSECURE_PLACEHOLDER_API_KEY:
            problems.append("ADMIN_API_KEY still holds the placeholder value")
        if len(secret) < 32:
            problems.append("ADMIN_API_KEY must be at least 32 characters in production")
        if self.ip_hash_salt.get_secret_value() == "rotate-me":
            problems.append("IP_HASH_SALT still holds the placeholder value")
        if self.debug:
            problems.append("DEBUG must be false in production")
        if "*" in self.cors_origin_list:
            problems.append("CORS_ORIGINS must not be a wildcard in production")
        if not self.base_url.startswith("https://"):
            problems.append("BASE_URL must use https in production")
        if not self.hsts_enabled:
            problems.append("HSTS_ENABLED should be true in production")

        if problems:
            raise ValueError(
                "Refusing to start with an insecure production configuration:\n  - "
                + "\n  - ".join(problems)
            )
        return self


def is_private_host(host: str, *, resolve: bool = False) -> bool:
    """Return True when `host` points at a non-public network location.

    Used by the URL validator to block SSRF-style short links. When `resolve` is
    True we additionally resolve DNS, which catches hostnames that deliberately
    point at 127.0.0.1 (a classic bypass).
    """
    candidates: list[str] = []

    try:
        # Literal IP (v4 or v6, possibly bracketed for v6 URLs).
        ip = ipaddress.ip_address(host.strip("[]"))
        candidates.append(str(ip))
    except ValueError:
        lowered = host.lower()
        if lowered in {"localhost", "localhost.localdomain"} or lowered.endswith(
            (".localhost", ".local", ".internal")
        ):
            return True
        if resolve:
            try:
                infos = socket.getaddrinfo(host, None)
            except OSError:
                # Unresolvable hosts are rejected by the caller separately; here
                # we simply cannot prove they are private.
                return False
            # `sockaddr[0]` is typed `str | int` because it is `int` for some
            # exotic address families; for AF_INET/AF_INET6 it is always the
            # address string, and anything else cannot be an IP anyway.
            candidates.extend(str(info[4][0]) for info in infos if isinstance(info[4][0], str))

    for candidate in candidates:
        try:
            ip_obj = ipaddress.ip_address(candidate)
        except ValueError:  # pragma: no cover - defensive
            continue
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            return True
    return False


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton.

    `lru_cache` makes this both a cache and a FastAPI-friendly dependency.

    NOTE: there is deliberately **no** module-level `settings = Settings()`
    binding. A module-level snapshot is captured at *import* time, which breaks
    any test that configures the environment after collection (our
    testcontainers fixtures do exactly that). Always call `get_settings()` at
    the point of use; the `lru_cache` makes it free, and
    `get_settings.cache_clear()` gives tests a clean reload hook.
    """
    return Settings()
