"""Tests for the Settings object.

The production-hardening validator is the single most security-relevant piece of
untested-by-default code in the application: it is the thing that converts a
misconfigured production deploy into a loud crash-loop instead of a silent
security hole. It gets first-class tests.

All of these are pure unit tests -- no Docker, no network.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings, is_private_host

# A configuration that passes every production check. Individual tests mutate
# one field at a time, so a failure names exactly which rule fired.
VALID_PRODUCTION: dict[str, object] = {
    "environment": "production",
    "debug": False,
    "base_url": "https://sho.rt",
    "admin_api_key": "a" * 48,
    "ip_hash_salt": "b" * 32,
    "cors_origins": "https://sho.rt",
    "hsts_enabled": True,
    "database_url": "postgresql+asyncpg://u:p@db:5432/x",
    "redis_url": "redis://cache:6379/0",
}


class TestProductionHardening:
    def test_a_valid_production_configuration_is_accepted(self) -> None:
        settings = Settings(**VALID_PRODUCTION)  # type: ignore[arg-type]
        assert settings.is_production is True

    @pytest.mark.parametrize(
        "override,expected_message",
        [
            ({"admin_api_key": "change-me-in-production"}, "placeholder"),
            ({"admin_api_key": "too-short"}, "at least 32 characters"),
            ({"ip_hash_salt": "rotate-me"}, "IP_HASH_SALT"),
            ({"debug": True}, "DEBUG must be false"),
            ({"cors_origins": "*"}, "wildcard"),
            ({"base_url": "http://sho.rt"}, "https"),
            ({"hsts_enabled": False}, "HSTS"),
        ],
    )
    def test_each_insecure_setting_is_rejected(
        self, override: dict[str, object], expected_message: str
    ) -> None:
        """Every one of these would be a real vulnerability if it shipped."""
        config = {**VALID_PRODUCTION, **override}

        with pytest.raises(ValidationError) as exc_info:
            Settings(**config)  # type: ignore[arg-type]

        assert expected_message in str(exc_info.value)

    def test_the_error_lists_every_problem_at_once(self) -> None:
        """One deploy, one crash, one complete list -- not a game of whack-a-mole."""
        config = {
            **VALID_PRODUCTION,
            "admin_api_key": "change-me-in-production",
            "debug": True,
            "hsts_enabled": False,
        }

        with pytest.raises(ValidationError) as exc_info:
            Settings(**config)  # type: ignore[arg-type]

        message = str(exc_info.value)
        assert "placeholder" in message
        assert "DEBUG must be false" in message
        assert "HSTS" in message

    def test_non_production_environments_are_not_hardened(self) -> None:
        """A developer must not need a 48-character key to run the app locally."""
        settings = Settings(environment="local", admin_api_key="change-me-in-production")
        assert settings.is_production is False


class TestEnvironmentVocabulary:
    """The app and the infrastructure must agree on what an environment is called.

    These are cross-boundary contract tests. They exist because the chart's own
    default (`environment: development`) was rejected by Settings, so every pod
    crash-looped on startup in a real deployment -- and nothing caught it,
    because `helm lint` and `helm template` render YAML without ever starting
    the application. Only an actual deploy surfaced it.
    """

    @pytest.mark.parametrize(
        # Every value terraform/variables.tf permits for `environment`. Inlined
        # rather than a class attribute so ruff's RUF012 (mutable class default)
        # does not fire on what is really just parametrize data.
        "environment",
        ["development", "staging", "production"],
    )
    def test_every_terraform_environment_is_accepted(self, environment: str) -> None:
        """A value Terraform accepts must never crash the application."""
        overrides: dict[str, object] = {"environment": environment}
        # Production additionally demands the hardening settings, so supply them
        # rather than skipping the case -- production is exactly the value most
        # worth checking.
        if environment == "production":
            overrides = {**VALID_PRODUCTION}

        settings = Settings(**overrides)  # type: ignore[arg-type]
        assert settings.environment == environment

    @pytest.mark.parametrize("environment", ["local", "test", "development", "staging"])
    def test_only_production_triggers_hardening(self, environment: str) -> None:
        """A placeholder key must not block a non-production deployment."""
        settings = Settings(environment=environment, admin_api_key="change-me-in-production")
        assert settings.is_production is False

    def test_the_helm_chart_default_is_deployable(self) -> None:
        """`values.yaml` ships `environment: development`. If that is not a legal
        value, the chart cannot deploy with its own defaults."""
        assert Settings(environment="development").environment == "development"

    def test_development_is_not_treated_as_local(self) -> None:
        """They are distinct concepts: `local` is a laptop, `development` is a
        real deployed environment on real infrastructure."""
        assert Settings(environment="development").is_testing is False
        assert Settings(environment="development").is_production is False


class TestUrlValidation:
    def test_a_synchronous_database_url_is_rejected(self) -> None:
        """The API is async; a psycopg2 DSN here would block the event loop."""
        with pytest.raises(ValidationError, match="async driver"):
            Settings(database_url="postgresql://u:p@db:5432/x")

    @pytest.mark.parametrize("url", ["http://cache:6379", "memcached://x", "cache:6379"])
    def test_a_non_redis_cache_url_is_rejected(self, url: str) -> None:
        with pytest.raises(ValidationError, match="redis://"):
            Settings(redis_url=url)

    @pytest.mark.parametrize("url", ["not-a-url", "ftp://sho.rt", "sho.rt", ""])
    def test_a_relative_base_url_is_rejected(self, url: str) -> None:
        """A bad BASE_URL means every short link handed to a user is unusable."""
        with pytest.raises(ValidationError, match="absolute http"):
            Settings(base_url=url)

    def test_celery_time_limits_must_be_ordered(self) -> None:
        """A soft limit above the hard limit means tasks are killed with no cleanup."""
        with pytest.raises(ValidationError, match="greater than"):
            Settings(celery_task_soft_time_limit=30, celery_task_time_limit=20)


class TestDerivedValues:
    def test_the_sync_dsn_swaps_the_driver(self) -> None:
        """The Celery worker is synchronous and needs psycopg2, not asyncpg."""
        settings = Settings(database_url="postgresql+asyncpg://u:p@db:5432/x")
        assert settings.sync_database_url == "postgresql+psycopg2://u:p@db:5432/x"

    def test_cors_origins_are_split_and_stripped(self) -> None:
        settings = Settings(cors_origins=" https://a.example , https://b.example ,, ")
        assert settings.cors_origin_list == ["https://a.example", "https://b.example"]

    def test_the_public_base_url_has_no_trailing_slash(self) -> None:
        """Otherwise every short URL would contain a double slash."""
        settings = Settings(base_url="https://sho.rt/")
        assert settings.public_base_url == "https://sho.rt"

    def test_the_test_environment_is_detected(self) -> None:
        assert Settings(environment="test").is_testing is True

    def test_secrets_are_not_rendered_in_repr(self) -> None:
        """A Settings object gets logged or dumped eventually; it must be safe."""
        settings = Settings(admin_api_key="super-secret-value")
        assert "super-secret-value" not in repr(settings)
        assert "super-secret-value" not in str(settings)
        # ...but is still retrievable deliberately.
        assert settings.admin_api_key.get_secret_value() == "super-secret-value"


class TestIsPrivateHost:
    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1",
            "10.0.0.5",
            "192.168.1.1",
            "172.16.0.1",
            # The single most valuable SSRF target in any cloud: it hands out
            # IAM credentials to anything that can reach it.
            "169.254.169.254",
            "localhost",
            "app.localhost",
            "service.internal",
            "0.0.0.0",
            "[::1]",
        ],
    )
    def test_private_and_loopback_hosts_are_detected(self, host: str) -> None:
        assert is_private_host(host) is True

    @pytest.mark.parametrize("host", ["example.com", "8.8.8.8", "1.1.1.1", "sho.rt"])
    def test_public_hosts_are_allowed(self, host: str) -> None:
        assert is_private_host(host) is False

    def test_dns_resolution_is_opt_in(self) -> None:
        """Resolution closes the "hostname pointing at 127.0.0.1" bypass.

        Without it we can only inspect literal addresses. `localhost` is caught
        by name either way, which is what makes this assertion stable offline.
        """
        assert is_private_host("localhost", resolve=False) is True
        assert is_private_host("localhost", resolve=True) is True

    def test_an_unresolvable_host_does_not_raise(self) -> None:
        """A DNS failure must not turn link creation into a 500."""
        assert is_private_host("no-such-host.invalid", resolve=True) is False


class TestTelemetry:
    """Telemetry must never be able to break the application.

    Every one of these asserts the same contract from a different angle: tracing
    is an optional, best-effort concern, and a missing package, an unreachable
    collector or a misconfigured endpoint must degrade observability rather than
    availability.
    """

    def test_it_is_a_no_op_when_disabled(self) -> None:
        from app.core.telemetry import setup_telemetry

        settings = Settings(otel_enabled=False)
        # No app or engine is touched at all on this path, so passing None is
        # itself the assertion.
        setup_telemetry(None, None, settings)  # type: ignore[arg-type]

    def test_enabling_it_never_raises(self) -> None:
        """Covers both worlds: with the OTel SDK installed the real setup runs;
        without it, the guarded ImportError path runs. Neither may raise."""
        from fastapi import FastAPI

        from app.core.telemetry import setup_telemetry, shutdown_telemetry
        from app.db.session import get_engine

        settings = Settings(
            otel_enabled=True,
            otel_console_export=False,
            # Deliberately unreachable: an exporter that cannot connect must not
            # stop the application from starting.
            otel_exporter_otlp_endpoint="http://127.0.0.1:1/unreachable",
            otel_traces_sampler_ratio=1.0,
        )

        setup_telemetry(FastAPI(), get_engine(), settings)
        shutdown_telemetry()

    def test_shutdown_is_idempotent(self) -> None:
        """Called from the lifespan's `finally`, possibly after a failed start."""
        from app.core.telemetry import shutdown_telemetry

        shutdown_telemetry()
        shutdown_telemetry()
