"""Application-specific Prometheus metrics.

`prometheus-fastapi-instrumentator` already gives us the RED basics
(`http_requests_total`, `http_request_duration_seconds`, in-progress gauge).
This module adds the *domain* signals that actually drive our SLOs and alerts:

* cache hit ratio -- the single most important scaling metric for a redirector;
  a drop below ~80% means the database is about to become the bottleneck.
* redirect outcome split -- 301 vs 404 tells you whether you are being scanned.
* click-event dispatch failures -- silent analytics loss is the classic failure
  mode of a fire-and-forget queue.

Metric naming follows the Prometheus conventions: `_total` suffix on counters,
base units (seconds, bytes), and labels with *bounded* cardinality. Note that we
never label by `short_code`: that would create one time series per link and
melt the TSDB.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

# --------------------------------------------------------------------------- #
# Link lifecycle
# --------------------------------------------------------------------------- #

LINKS_CREATED = Counter(
    "urlshortener_links_created_total",
    "Number of short links successfully created.",
    labelnames=("alias_type",),  # "custom" | "generated"
)

LINK_CREATION_FAILURES = Counter(
    "urlshortener_link_creation_failures_total",
    "Number of rejected link-creation attempts, by reason.",
    labelnames=("reason",),  # "alias_taken" | "invalid_url" | "collision_exhausted"
)

SHORT_CODE_COLLISIONS = Counter(
    "urlshortener_short_code_collisions_total",
    "Random short-code collisions that forced a regeneration. A sustained rise "
    "means the keyspace is saturating and SHORT_CODE_LENGTH should grow.",
)

# --------------------------------------------------------------------------- #
# Redirects
# --------------------------------------------------------------------------- #

REDIRECTS = Counter(
    "urlshortener_redirects_total",
    "Redirect lookups by outcome.",
    labelnames=("outcome",),  # "hit" | "miss"
)

REDIRECT_RESOLUTION_SECONDS = Histogram(
    "urlshortener_redirect_resolution_seconds",
    "Time spent resolving a short code to its destination (cache + DB).",
    labelnames=("source",),  # "cache" | "database" | "negative_cache"
    # Buckets tuned for a sub-10ms cached path; the p95 SLO is 200ms end to end.
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
)

# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #

CACHE_OPERATIONS = Counter(
    "urlshortener_cache_operations_total",
    "Cache-aside outcomes.",
    labelnames=("operation", "result"),  # ("lookup", "hit"|"miss"|"negative"|"error")
)

# --------------------------------------------------------------------------- #
# Async click pipeline
# --------------------------------------------------------------------------- #

CLICK_EVENTS_DISPATCHED = Counter(
    "urlshortener_click_events_dispatched_total",
    "Click events handed to the Celery broker, by dispatch outcome.",
    labelnames=("status",),  # "queued" | "failed"
)

CLICK_EVENTS_PERSISTED = Counter(
    "urlshortener_click_events_persisted_total",
    "Click events written to PostgreSQL by the worker.",
    labelnames=("status",),  # "ok" | "unknown_link" | "error"
)

# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #

RATE_LIMIT_DECISIONS = Counter(
    "urlshortener_rate_limit_decisions_total",
    "Rate limiter decisions.",
    labelnames=("decision", "scope"),  # ("allowed"|"rejected"|"failed_open", "read"|"write")
)

# --------------------------------------------------------------------------- #
# Dependencies
# --------------------------------------------------------------------------- #

DEPENDENCY_UP = Gauge(
    "urlshortener_dependency_up",
    "1 when the dependency responded to its last health probe, else 0.",
    labelnames=("dependency",),  # "postgres" | "redis"
)


def cache_hit_ratio_hint() -> str:
    """The PromQL used by both the Grafana panel and the alert rule.

    Kept next to the metric definitions so the query cannot silently drift away
    from the label names it depends on.
    """
    return (
        'sum(rate(urlshortener_cache_operations_total{result="hit"}[5m]))\n'
        "  /\n"
        'clamp_min(sum(rate(urlshortener_cache_operations_total{operation="lookup"}[5m])), 1e-9)'
    )
