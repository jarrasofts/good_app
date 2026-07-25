"""Performance guard-rails.

This file is **not** the load test. Real load testing lives in
`scripts/load-test.js` (k6) and runs against a deployed environment, because
meaningful numbers need real network, real connection pools and real
concurrency -- none of which an in-process ASGI transport reproduces.

What *does* belong here:

* micro-benchmarks of the pure-CPU hot-path helpers, which are meaningful
  in-process and catch an accidental `O(n^2)` or a swap to a slow crypto call;
* structural assertions that the resolution path issues the number of queries
  we think it does (an N+1 regression is a performance bug that unit tests
  normally miss entirely);
* a machine-readable statement of the SLOs, kept next to the code so the k6
  thresholds, the Grafana panels and the alert rules cannot drift apart.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

# The event-loop scope is set globally in pyproject.toml
# (`asyncio_default_test_loop_scope = "session"`), so no per-module mark
# is needed -- and a module-level mark would wrongly apply the asyncio
# marker to the synchronous tests in this file too.

REPO_ROOT = Path(__file__).resolve().parents[3]

# The service-level objectives. Referenced by:
#   scripts/load-test.js          (k6 thresholds)
#   monitoring/alerting-rules.yml (PrometheusRule expressions)
#   docs/runbook.md               (what "degraded" means)
SLO = {
    "redirect_p95_ms": 200,
    "redirect_p99_ms": 500,
    "create_link_p95_ms": 400,
    "error_rate_max": 0.01,
    "cache_hit_ratio_min": 0.80,
}


@pytest.mark.performance
class TestHotPathMicroBenchmarks:
    def test_short_code_generation_is_cheap(self) -> None:
        """Code generation must not dominate link creation.

        `secrets.choice` is a CSPRNG call per character. 10k codes in well under
        a second confirms the CSPRNG is not being re-seeded per call, which is
        the failure mode when someone swaps the implementation.
        """
        from app.core.security import generate_short_code

        started = time.perf_counter()
        for _ in range(10_000):
            generate_short_code(7)
        elapsed = time.perf_counter() - started

        assert elapsed < 1.0, f"10k short codes took {elapsed:.3f}s"

    def test_alias_sanitisation_is_linear(self) -> None:
        """Catastrophic backtracking in the sanitiser would be a DoS vector."""
        from app.core.security import AliasValidationError, sanitize_alias

        pathological = "a-" * 5_000
        started = time.perf_counter()
        with pytest.raises(AliasValidationError):
            sanitize_alias(pathological, max_length=20)
        elapsed = time.perf_counter() - started

        assert elapsed < 0.1, f"sanitiser took {elapsed:.3f}s on a 10k-char input"

    def test_ip_hashing_is_cheap(self) -> None:
        """Hashing runs on every redirect; a slow KDF here would be fatal."""
        from app.core.security import hash_ip

        started = time.perf_counter()
        for index in range(10_000):
            hash_ip(f"203.0.113.{index % 256}", "salt")
        elapsed = time.perf_counter() - started

        assert elapsed < 0.5, f"10k IP hashes took {elapsed:.3f}s"


@pytest.mark.integration
@pytest.mark.performance
class TestQueryEfficiency:
    async def test_cached_redirect_issues_zero_queries(
        self, client: Any, created_link: dict[str, Any], mocker: Any
    ) -> None:
        """The whole point of the cache: a hot link never touches PostgreSQL."""
        from sqlalchemy.ext.asyncio import AsyncSession

        short_code = created_link["short_code"]
        await client.get(f"/{short_code}")  # warm

        spy = mocker.spy(AsyncSession, "execute")
        await client.get(f"/{short_code}")

        assert spy.call_count == 0

    async def test_analytics_is_a_single_aggregate_query(
        self, client: Any, db_session: Any, admin_headers: dict[str, str], mocker: Any
    ) -> None:
        """N+1 guard: one GROUP BY, not one query per link."""
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import AsyncSession

        from app.db.models import ClickEvent, Link

        for index in range(10):
            link = Link(short_code=f"perf{index:02d}", long_url="https://example.com/p")
            db_session.add(link)
            await db_session.flush()
            db_session.add(
                ClickEvent(link_id=link.id, short_code=link.short_code, user_agent="perf")
            )
        await db_session.commit()
        assert (await db_session.execute(select(Link))).scalars().all()

        spy = mocker.spy(AsyncSession, "execute")
        response = await client.get("/api/analytics", headers=admin_headers)

        assert response.status_code == 200
        assert len(response.json()["items"]) == 10
        assert spy.call_count == 1, "analytics must be exactly one aggregate query"


@pytest.mark.performance
class TestLoadTestContract:
    """Keep the k6 script and the SLOs in this file honest about each other."""

    def test_k6_script_exists(self) -> None:
        script = REPO_ROOT / "scripts" / "load-test.js"
        assert script.is_file(), (
            "scripts/load-test.js is the real load test. Run it with:\n"
            "  k6 run -e BASE_URL=https://staging.example.com scripts/load-test.js"
        )

    def test_k6_thresholds_match_the_declared_slos(self) -> None:
        """A threshold that drifts from the SLO makes the load test meaningless."""
        script = (REPO_ROOT / "scripts" / "load-test.js").read_text(encoding="utf-8")

        assert f"p(95)<{SLO['redirect_p95_ms']}" in script
        assert f"p(99)<{SLO['redirect_p99_ms']}" in script
        assert f"rate<{SLO['error_rate_max']}" in script

    def test_alert_rules_reference_the_same_p95_budget(self) -> None:
        rules = (REPO_ROOT / "monitoring" / "alerting-rules.yml").read_text(encoding="utf-8")
        # 200ms expressed in seconds, as Prometheus histograms record it.
        assert "0.2" in rules
