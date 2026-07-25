# Architecture Decision Records

Each record captures a decision that was not obvious, the alternatives that were
seriously considered, and — most importantly — the cost we accepted. A decision
record with no downside listed is marketing, not engineering.

Format: context → decision → consequences (good and bad) → what would change our
mind.

| # | Decision | Status |
|---|----------|--------|
| [ADR-001](#adr-001-postgresql-as-the-system-of-record) | PostgreSQL as the system of record | Accepted |
| [ADR-002](#adr-002-redis-cache-aside-on-the-redirect-path) | Redis cache-aside on the redirect path | Accepted |
| [ADR-003](#adr-003-celery-for-asynchronous-click-processing) | Celery for asynchronous click processing | Accepted |
| [ADR-004](#adr-004-fastapi-and-async-python) | FastAPI and async Python | Accepted |
| [ADR-005](#adr-005-random-base62-short-codes-with-optimistic-insertion) | Random base62 short codes with optimistic insertion | Accepted |
| [ADR-006](#adr-006-301-permanent-redirects) | 301 permanent redirects | Accepted |
| [ADR-007](#adr-007-a-static-admin-api-key-for-analytics) | A static admin API key for analytics | Accepted |
| [ADR-008](#adr-008-redis-sliding-window-rate-limiting-that-fails-open) | Redis sliding-window rate limiting that fails open | Accepted |
| [ADR-009](#adr-009-testcontainers-instead-of-mocks) | Testcontainers instead of mocks | Accepted |
| [ADR-010](#adr-010-negative-caching-of-unknown-short-codes) | Negative caching of unknown short codes | Accepted |

---

## ADR-001: PostgreSQL as the system of record

**Status:** Accepted · 2026-01

### Context

We need durable storage for two very different workloads:

* `links` — small, read-mostly, point lookups by a unique key. Perhaps tens of
  millions of rows.
* `click_events` — append-only, write-heavy, queried only as a time-windowed
  aggregate. Potentially billions of rows.

The naive reading is "key-value lookups, so use a key-value store".

### Decision

Use **PostgreSQL** for both, with Redis as a cache in front (ADR-002).

### Alternatives considered

**DynamoDB.** Genuinely well suited to the `links` table: a single-key lookup at
any scale for a predictable cost. Rejected because the *analytics* query —
"group the last 24 hours of events by link, order by count, take the top ten" —
is precisely what DynamoDB cannot do. Serving it would mean either a full table
scan, a second aggregation system (Kinesis → Lambda → a materialised counter
table), or DynamoDB Streams into something else. That is three moving parts
where PostgreSQL needs one `GROUP BY` and one index.

**Cassandra / ScyllaDB.** Excellent for the click event write path. Same problem
as DynamoDB for the aggregate, plus significant operational weight. The write
volume this application realistically sees is orders of magnitude below where
Cassandra starts to pay for itself.

**MongoDB.** No compelling advantage. We have a fixed, well-understood schema —
which is an argument *for* a relational database, not against one.

### Consequences

**Good**

* One database to operate, back up, monitor and understand.
* The unique index on `short_code` gives correct concurrent alias claiming for
  free (see ADR-005), which a store with eventually-consistent secondary indexes
  cannot.
* The analytics query is one statement served by one index.
* Transactions, foreign keys and `ON DELETE CASCADE` mean the data cannot become
  internally inconsistent.
* RDS gives Multi-AZ failover, point-in-time recovery and automated patching
  without us building any of it.

**Bad — and this is the real cost**

* `click_events` grows without bound and PostgreSQL does not shard itself. At
  roughly 100M rows the analytics query will slow noticeably and the table will
  dominate storage cost.
* A single writer. Read replicas help the analytics query, not the click ingest.
* Vertical scaling has a ceiling and reaching it involves downtime.

### What we would do about the growth

The mitigation is planned, not hypothetical, and in this order:

1. **Time-based partitioning** of `click_events` (monthly, via `pg_partman`).
   The 24-hour analytics query then touches one partition, and dropping old data
   becomes an instant `DROP TABLE` instead of a multi-hour `DELETE`.
2. **Continuous aggregates** — a `click_counts_hourly` rollup table maintained
   by the worker. The dashboard reads the rollup; raw events become a debugging
   detail with a short retention.
3. **Cold storage** — events older than 90 days to S3/Parquet, queried with
   Athena when anyone actually asks.

Only if all three prove insufficient does a purpose-built time-series store
(TimescaleDB, ClickHouse) become the right answer.

### What would change our mind

Sustained write volume above ~50k click events per second, or a product
requirement for sub-second real-time analytics across a multi-year window.

---

## ADR-002: Redis cache-aside on the redirect path

**Status:** Accepted · 2026-01

### Context

The redirect is the only endpoint whose latency users perceive, and it runs at
roughly a thousand times the rate of every other endpoint combined. Its work is
trivial — one key lookup — but doing that lookup against PostgreSQL on every
request couples redirect availability to database availability and puts the
database on the critical path of the highest-volume operation in the system.

### Decision

**Cache-aside** (lazy loading) in Redis:

1. `GET link:{code}` — hit returns immediately.
2. Miss → `SELECT` from PostgreSQL → populate the cache with a TTL → return.
3. Link creation **writes through**, so a brand-new link is already cached when
   the user pastes it somewhere.

Every Redis operation is wrapped so that an error degrades to a database read
rather than an error response.

### Alternatives considered

**Write-through caching only.** Rejected: it does not help after a cache
restart, and a cold Redis would send 100% of traffic to PostgreSQL at once.
Cache-aside self-heals.

**Read-through via a caching proxy.** More infrastructure, and it removes our
ability to implement negative caching (ADR-010) and per-key TTL policy.

**In-process caching (`functools.lru_cache`).** Free and extremely fast, but
each pod has its own cache, so the hit ratio falls as you scale out — exactly
backwards. It also cannot be invalidated across pods. Worth adding *in front of*
Redis later as an L1, not instead of it.

### Consequences

**Good**

* p95 on the hot path drops from ~15ms to ~2ms.
* The database sees a small fraction of redirect traffic, so it can be sized for
  writes rather than reads.
* Redis is stateless from the application's point of view: losing it costs
  latency, not correctness.

**Bad**

* Another component to run and monitor.
* Stale reads are possible for up to the TTL if a link is edited. Acceptable
  here because links are effectively immutable; a product that allows editing
  destinations must invalidate on write (`LinkService.invalidate` exists for
  exactly that).
* A thundering herd is possible on a popular key expiring under high load.
  Not mitigated today; the fix if it bites is a short probabilistic early
  refresh or a per-key lock.

### Operational note

The **cache hit ratio is the single most predictive metric** for this service.
It degrades before latency does, which is why it has its own alert at 80% (see
`monitoring/alerting-rules.yml`) — that alert fires before the latency SLO alert
would.

---

## ADR-003: Celery for asynchronous click processing

**Status:** Accepted · 2026-01

### Context

Every redirect should record a click event. Writing that row synchronously
means:

* redirect latency includes a database write;
* redirect *availability* depends on database write availability;
* a traffic spike becomes a write spike against the primary, which is the
  resource least able to absorb it.

That trade is unacceptable for the reason stated in ADR-002: the redirect is the
only thing users perceive.

### Decision

Publish a task to **Celery** (Redis broker) and return the 301 immediately. A
separately scaled worker pool consumes the queue and writes to PostgreSQL.

Dispatch is explicitly **best-effort**: if the broker is unreachable we log,
increment a counter, and still serve the redirect.

### Alternatives considered

**FastAPI `BackgroundTasks`.** Zero infrastructure and genuinely tempting.
Rejected because the work runs in the same process: a pod terminating mid-flight
loses the events, there is no retry, and — worst of all — the write still
competes with request handling for the same event loop. It moves the latency
without removing the coupling.

**Write to Redis, batch-flush with a cron.** Fewer moving parts than Celery.
Rejected because it reimplements a queue badly: no acknowledgement, no retry, no
visibility, and a flush failure silently loses a whole batch.

**Kafka / Kinesis.** The right answer at a much larger scale, and the natural
migration if click volume grows an order of magnitude. Rejected today as
disproportionate: we already run Redis, and Celery on Redis is roughly zero
additional operational surface.

**Fire-and-forget UDP to a collector.** Lowest possible latency. Rejected: no
delivery guarantee at all, and it needs a collector we would have to write.

### Consequences

**Good**

* Redirect latency is independent of database write latency.
* The worker scales independently of the API — the whole point of separating
  them.
* `acks_late` + retries mean a worker crash re-delivers rather than loses.
* A worker backlog degrades analytics freshness, never redirects.

**Bad**

* Analytics are eventually consistent, typically by a second or two. The
  dashboard says so.
* Click events *can* be lost if Redis loses its queue. We accept this
  explicitly: analytics are not billing data. Redis AOF with `everysec`
  bounds the loss to about one second.
* One more deployment to operate, and its own failure mode (a growing queue) to
  monitor.
* `acks_late` means at-least-once delivery, so a duplicate click is possible if
  a worker dies after writing but before acknowledging. Acceptable for
  approximate counts; deduplication would need an idempotency key.

### Why the worker is synchronous

Celery's pre-fork pool is process-based and its task bodies are synchronous.
Running an async engine inside a forked worker to perform a single `INSERT`
costs more than it saves, so the worker uses psycopg2 with a small pool. The API
remains fully async. See `app/core/celery_app.py`.

---

## ADR-004: FastAPI and async Python

**Status:** Accepted · 2026-01

### Context

The workload is almost pure I/O: a Redis round trip, occasionally a PostgreSQL
round trip, and a broker publish. There is essentially no CPU work on the hot
path.

### Decision

**FastAPI** on **uvicorn**, with async all the way down (asyncpg,
`redis.asyncio`, SQLAlchemy 2.0 async).

### Alternatives considered

**Flask/Django + gunicorn (sync workers).** Each concurrent request occupies a
whole worker process while it waits on I/O. Serving 1,000 concurrent redirects
would need ~1,000 processes; an event loop needs one. For an I/O-bound service
this is the difference between 4 pods and 40.

**Go.** Genuinely faster and with a smaller memory footprint. Rejected on team
and ecosystem grounds rather than technical ones — and the bottleneck here is
Redis and PostgreSQL, not the language runtime. Python's cost is real but it is
not what limits this system.

**Node.js.** Comparable I/O model. No decisive advantage, and it would fragment
the stack.

### Consequences

**Good**

* Thousands of concurrent connections per process.
* Pydantic v2 validation is Rust-backed and fast enough for the hot path.
* An OpenAPI schema for free, which the frontend types and the contract test
  both depend on.
* Type hints plus `mypy --strict` catch a real class of bug before runtime.

**Bad**

* **A single blocking call stalls every concurrent request on that worker.**
  This is the defining hazard of the architecture and it is why
  `dispatch_click_event` wraps Celery's synchronous publish in
  `asyncio.to_thread`, and why the `ASYNC` ruff ruleset is enabled in CI.
* Async debugging is harder; a stack trace crosses task boundaries.
* The async ecosystem is smaller — every library must have an async driver or it
  must be pushed to a thread.

---

## ADR-005: Random base62 short codes with optimistic insertion

**Status:** Accepted · 2026-01

### Context

Every link needs a short, unique, URL-safe code.

### Decision

Seven characters drawn from base62 using `secrets.choice` (a CSPRNG). Insert
optimistically and let the unique index arbitrate; retry on
`IntegrityError`, up to five attempts.

### Alternatives considered

**A monotonic counter, base62-encoded.** Guarantees uniqueness with no
collisions and produces the shortest possible codes. Rejected for two reasons:
it needs a distributed counter (a database sequence becomes a write hotspot),
and the codes are **enumerable** — `/1`, `/2`, `/3` walks every link ever
created, including ones users assume are unlisted. That is a privacy failure,
not an aesthetic one.

**Snowflake IDs.** Solves the distributed-counter problem, still enumerable, and
produces longer codes.

**A hash of the URL.** Gives deduplication for free. Rejected: two users
shortening the same URL then share a link and therefore share analytics, and
deleting one deletes the other's.

**`SELECT` to check, then `INSERT`.** Rejected outright — there is a race window
between the check and the write, so under concurrency it produces
duplicate-key 500s. The unique index is the only correct arbiter.

### Consequences

**Good**

* Unpredictable: enumeration requires brute force over 3.5 × 10¹² possibilities.
* No coordination between pods — each generates independently.
* Correct under concurrency by construction, not by locking.
* One round trip in the common case.

**Bad**

* Collisions are possible. At 10⁹ stored links the probability on any single
  attempt is ~0.03%, and five attempts makes exhaustion vanishingly unlikely —
  but it is not zero, hence the `urlshortener_short_code_collisions_total`
  metric and its alert.
* Codes are longer than a counter would produce at low link counts.

### Scaling the keyspace

`SHORT_CODE_LENGTH` is configuration. Raising it affects only newly generated
codes; existing links keep working. The collision metric is the signal to raise
it, and the alert fires long before creation actually fails.

---

## ADR-006: 301 permanent redirects

**Status:** Accepted · 2026-01

### Context

A redirect can be 301 (permanent, cacheable by default) or 302/307 (temporary,
not cached by default).

### Decision

**301**, with an explicit `Cache-Control: public, max-age=300, immutable`.

### Consequences

**Good**

* Browsers that have followed a link once never ask us again. At scale this is a
  very large, entirely free reduction in traffic.
* CDNs and corporate proxies can serve the redirect without reaching us at all.
* The lowest possible latency for a repeat visitor: zero network requests.

**Bad — and these are significant**

* **Clicks served from a browser cache are invisible to our analytics.** Our
  numbers systematically undercount repeat visits.
* **The mapping is effectively immutable for anyone who cached it.** If a
  destination ever needs to change, cached clients keep going to the old one,
  potentially for a very long time. Some browsers cache a 301 until the profile
  is cleared.

We accept both because this product's links are immutable by design and because
the traffic reduction is worth more than exact repeat-visit counts.

`max-age=300` rather than a year is a deliberate hedge: intermediary caches get
a bounded lifetime even though browsers may keep the 301 longer.

### What would change our mind

Any product requirement for editable destinations, link expiry that must take
effect immediately, or exact click counts. The change is a one-line switch to
302 plus `Cache-Control: no-store`, and it would roughly double our redirect
traffic.

---

## ADR-007: A static admin API key for analytics

**Status:** Accepted · 2026-01

### Context

The analytics endpoint exposes aggregate business data. It has exactly one
consumer: an internal dashboard used by a handful of operators.

### Decision

A single static key in the `X-API-Key` header, compared with
`hmac.compare_digest`, sourced from the environment.

### Alternatives considered

**OAuth2 / OIDC.** The correct answer for multi-user, auditable access, and the
intended migration. Rejected today as disproportionate: it needs an identity
provider, token refresh, and session management for one dashboard used by five
people.

**JWT signed by us.** All of the complexity of key management with none of the
benefits of a real IdP for a single consumer.

**mTLS.** Strong, and awkward to use from a browser.

### Consequences

**Good**

* Trivial to reason about and to test, and there is no auth code to get subtly
  wrong.
* Constant-time comparison, so response timing does not leak how many leading
  characters were correct.
* 401 with an identical body for both missing and incorrect keys — the endpoint
  does not confirm whether a given key exists.
* The dependency is injected, so replacing it with OIDC changes one function.

**Bad**

* **No per-user attribution.** Everyone shares one identity, so an audit log
  cannot say who ran a report.
* **Rotation is disruptive** — changing the key logs everyone out at once.
* A leaked key grants full analytics access until someone notices.

### Mitigations in place

The key never appears in a log line (`censor_sensitive_values` in
`app/core/logging.py`), never in a URL (header only, so it stays out of access
logs and browser history), and the frontend stores it in `sessionStorage` rather
than `localStorage` so it is cleared when the tab closes.

### What would change our mind

More than one privileged consumer, any compliance requirement for per-user
audit, or the first time someone asks "who pulled that report?".

---

## ADR-008: Redis sliding-window rate limiting that fails open

**Status:** Accepted · 2026-01

### Context

A public URL shortener attracts abuse: bulk link creation for spam, and
short-code enumeration. Rate limiting must work across all API pods, which rules
out anything in-process.

### Decision

A **sliding window** implemented with a Redis sorted set, executed atomically in
a Lua script. Separate, much tighter budgets for writes than for reads. **Fails
open** when Redis is unavailable.

### Why a sliding window rather than a fixed one

A fixed window ("100 per minute, reset on the minute") permits a burst of 200
across the boundary — 100 at 11:59:59 and 100 at 12:00:00. A sliding window
counts the trailing N seconds from *now*, so the limit holds at every instant.

### Why Lua rather than a client-side pipeline

The read-then-write sequence must be atomic. With a pipeline, two concurrent
requests can both observe `count = limit - 1` and both proceed. Redis executes a
script atomically, which closes that race.

### Why fail open

This is the contentious part, so the reasoning is explicit.

Failing **closed** means a Redis outage returns 429 for every request —
converting a cache degradation into a total outage of the redirect service. For
a public redirector, availability is worth more than perfect enforcement of a
limit that exists to deter abuse, not to enforce a contract.

The danger of failing open is that it is *silent*. That is mitigated by the
`urlshortener_rate_limit_decisions_total{decision="failed_open"}` counter and a
dedicated alert, so the degradation is visible within five minutes.

### Consequences

**Good**

* Correct under concurrency and across pods.
* Self-cleaning: `PEXPIRE` on every write means no cron or reaper.
* Precise `Retry-After`, computed from when the oldest entry actually expires.
* A Redis outage degrades protection, not availability.

**Bad**

* One Redis round trip per request (~0.5ms).
* Memory is O(requests in window) per client — bounded by the limit itself.
* Per-IP is a blunt instrument: it penalises users behind a shared NAT and does
  nothing against a distributed attacker.
* During a Redis outage there is effectively no rate limiting.

### Trusted proxy hops

`X-Forwarded-For` is client-controllable. We count `TRUSTED_PROXY_HOPS` entries
from the **right** — the ones our own infrastructure appended — rather than
taking the left-most. Taking the left-most would let any client spoof its
identity and escape the limit entirely. Getting this number wrong in either
direction is a real vulnerability, which is why it is per-environment
configuration with a comment on every occurrence.

---

## ADR-009: Testcontainers instead of mocks

**Status:** Accepted · 2026-01

### Context

The integration tests need PostgreSQL and Redis.

### Decision

**Testcontainers** — real PostgreSQL and Redis in throwaway Docker containers,
started once per test session.

### Alternatives considered

**SQLite in place of PostgreSQL.** Fast and dependency-free. Rejected: it does
not have our types (`TIMESTAMPTZ`, `BIGINT` identity), does not enforce
constraints identically, has different transaction and locking semantics, and
does not support the SQL our analytics query generates. Tests would pass against
a database we do not run.

**`fakeredis`.** Better than nothing, but it does not execute Lua scripts
identically, which is precisely the part of the rate limiter most worth testing.

**Mocking the repository layer.** Tests the mock. The interesting bugs in this
application live in SQL semantics, index behaviour, unique-constraint races and
Redis TTLs — none of which a stub reproduces.

**A shared CI database.** Tests interfere, and a local run needs a database
someone has to provision.

### Consequences

**Good**

* The unique-constraint race in ADR-005 is genuinely exercised — four concurrent
  requests, exactly one 201.
* Cache TTLs, negative caching and the Lua rate limiter are tested against real
  Redis.
* The migration chain is validated on every run, because the fixture runs
  `alembic upgrade head` rather than `create_all`.
* No divergence between the test database and production.

**Bad**

* Docker is required. Contributors without it skip the integration tests (the
  fixture skips rather than fails, so the unit tests still give signal).
* ~15 seconds of container startup per session.
* CI needs a Docker-capable runner.

### Cost control

Containers are session-scoped; per-test isolation comes from
`TRUNCATE ... RESTART IDENTITY CASCADE` plus `FLUSHDB`, which is milliseconds
rather than seconds. Restarting a container per test would make the suite
unusably slow and is the most common way this approach gets abandoned.

---

## ADR-010: Negative caching of unknown short codes

**Status:** Accepted · 2026-01

### Context

Short-code scanners are a constant background: a bot walks `/aaaaaaa`,
`/aaaaaab`, … looking for links. Every one of those is a cache miss and
therefore, without intervention, a database query. An attacker can generate
misses far faster than we can serve them from PostgreSQL.

### Decision

Cache the *absence* of a code under a distinct sentinel value, with a much
shorter TTL (30s) than a real entry (1h).

### Consequences

**Good**

* The cheapest possible mitigation for scanning: the second request for any
  given non-existent code never reaches the database.
* It composes with rate limiting rather than duplicating it — the limiter caps
  request *rate*, negative caching caps database *load*.

**Bad**

* A short code that is registered within the negative TTL 404s for up to 30
  seconds. Mitigated by write-through caching on creation, which overwrites the
  sentinel immediately for the code being created.
* Cache memory is consumed by codes that do not exist. Bounded by the TTL and by
  `volatile-lru` eviction.

### Why the TTLs differ by two orders of magnitude

A positive entry is safe to cache for a long time because links are immutable.
A negative entry is a statement about the *current* state of a mutable namespace
— someone can claim that alias a second later — so it must expire quickly. Using
one TTL for both would force a choice between a poor hit ratio and a long window
of incorrect 404s.
