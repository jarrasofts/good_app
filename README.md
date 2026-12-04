# URL Shortener

[![CI · Backend](https://github.com/example-org/urlshortener/actions/workflows/ci-backend.yml/badge.svg)](https://github.com/example-org/urlshortener/actions/workflows/ci-backend.yml)
[![CI · Frontend](https://github.com/example-org/urlshortener/actions/workflows/ci-frontend.yml/badge.svg)](https://github.com/example-org/urlshortener/actions/workflows/ci-frontend.yml)
[![Terraform](https://github.com/example-org/urlshortener/actions/workflows/terraform.yml/badge.svg)](https://github.com/example-org/urlshortener/actions/workflows/terraform.yml)
[![Deploy](https://github.com/example-org/urlshortener/actions/workflows/deploy.yml/badge.svg)](https://github.com/example-org/urlshortener/actions/workflows/deploy.yml)
[![codecov](https://codecov.io/gh/example-org/urlshortener/branch/main/graph/badge.svg)](https://codecov.io/gh/example-org/urlshortener)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A URL shortener with click analytics. Three endpoints, and everything around
them that a service actually needs in production.

**The domain is deliberately trivial.** The interesting part is what surrounds
it: cache-aside on the hot path, asynchronous click processing, sliding-window
rate limiting, structured logging with correlation IDs, distributed tracing,
SLO-backed alerts, Helm charts with sane probes, Terraform for the whole AWS
footprint, and a test suite that runs against real PostgreSQL and Redis rather
than mocks.

---

## Quick start

```bash
git clone https://github.com/example-org/urlshortener.git
cd urlshortener
cp .env.example .env
docker compose up --build
```

Then open **<http://localhost:8080>**.

> `.env` sets `COMPOSE_FILE=docker/docker-compose.yml`, which is why a bare
> `docker compose up` from the repository root finds the stack. Without a
> `.env`, run `docker compose -f docker/docker-compose.yml up` instead.

| URL | What |
|-----|------|
| <http://localhost:8080> | The app — create a link |
| <http://localhost:8080/analytics> | Dashboard (key: `local-dev-admin-key-change-me`) |
| <http://localhost:8000/docs> | Swagger UI |
| <http://localhost:8000/metrics> | Prometheus metrics |

Verify the whole path end to end:

```bash
./scripts/smoke-test.sh http://localhost:8080
```

---

## The API

### `POST /api/links`

```bash
curl -X POST http://localhost:8080/api/links \
  -H 'Content-Type: application/json' \
  -d '{"long_url": "https://example.com/a/very/long/url", "custom_alias": "promo"}'
```

```json
{
  "short_code": "promo",
  "short_url": "http://localhost:8080/promo",
  "long_url": "https://example.com/a/very/long/url",
  "is_custom": true,
  "created_at": "2026-07-25T10:15:00Z",
  "expires_at": null
}
```

`custom_alias` is optional, must match `^[a-zA-Z0-9-]+$`, must be 3–19
characters, and must not be a reserved word (`api`, `docs`, `metrics`, …). It is
sanitised and then validated against a strict allowlist, so XSS through this
field is impossible by construction.

### `GET /{short_code}`

```bash
curl -i http://localhost:8080/promo
```

```
HTTP/1.1 301 Moved Permanently
Location: https://example.com/a/very/long/url
Cache-Control: public, max-age=300, immutable
Referrer-Policy: no-referrer
```

Served from Redis in the common case. The click event is published to Celery and
recorded asynchronously — the redirect never waits for it, and never fails
because of it.

### `GET /api/analytics`

```bash
curl http://localhost:8080/api/analytics \
  -H 'X-API-Key: local-dev-admin-key-change-me'
```

Top 10 links by clicks in the last 24 hours. `?limit=` and `?window_hours=`
override the defaults, which matters during an incident when the question is
really "top 50 in the last hour".

---

## Architecture

```mermaid
graph LR
    U["Visitor"] -->|"GET /{code}"| N["nginx<br/>frontend pod"]
    N --> A["FastAPI"]
    A -->|"1 · GET"| R[("Redis<br/>cache")]
    A -.->|"2 · on miss"| P[("PostgreSQL")]
    A -->|"3 · publish"| Q[("Redis<br/>broker")]
    A -->|"301"| U
    Q --> W["Celery worker"]
    W --> P

    style R fill:#fee2e2,stroke:#dc2626
    style P fill:#dbeafe,stroke:#2563eb
    style Q fill:#fee2e2,stroke:#dc2626
```

Full C4 diagrams — context, containers, components, sequences and the deployment
topology — are in [docs/C4-diagrams.md](docs/C4-diagrams.md).

### The one idea worth understanding

**The redirect is the only thing users perceive, so nothing is allowed on its
critical path that does not have to be there.**

Everything else follows:

| Decision | Consequence |
|----------|-------------|
| Redis cache-aside | p95 drops from ~15ms to ~2ms; PostgreSQL sees a fraction of read traffic |
| Click events via Celery | Redirect latency and availability are independent of database *write* capacity |
| Negative caching of unknown codes | A short-code scanner cannot turn into database load |
| 301 with `Cache-Control` | Repeat visitors never reach us at all |
| Rate limiter fails open | A Redis outage degrades protection, not availability |

Each of those has a documented cost. They are all written down, with the
alternatives that were rejected and why, in [docs/ADR.md](docs/ADR.md).

### Stack

| Layer | Choice | Why |
|-------|--------|-----|
| API | Python 3.12, FastAPI, uvicorn | I/O-bound workload; one process serves thousands of concurrent connections ([ADR-004](docs/ADR.md#adr-004-fastapi-and-async-python)) |
| Validation | Pydantic v2 | Rust-backed, fast enough for the hot path |
| Database | PostgreSQL 16, SQLAlchemy 2.0 async, Alembic | The analytics `GROUP BY` is the requirement a key-value store cannot meet ([ADR-001](docs/ADR.md#adr-001-postgresql-as-the-system-of-record)) |
| Cache & broker | Redis 7 | Cache-aside, sliding-window rate limits, Celery broker ([ADR-002](docs/ADR.md#adr-002-redis-cache-aside-on-the-redirect-path)) |
| Queue | Celery (prefork) | Keeps the click write off the redirect path ([ADR-003](docs/ADR.md#adr-003-celery-for-asynchronous-click-processing)) |
| Frontend | React 18, TypeScript, Vite, Tailwind | Two routes; nginx serves the build and proxies the API |
| Runtime | Docker (multi-stage, non-root), Kubernetes, Helm | |
| Infrastructure | Terraform → EKS, RDS, ElastiCache | |
| Observability | OpenTelemetry, structlog, Prometheus, Grafana | |

---

## Repository layout

```
.
├── backend/                 FastAPI application
│   ├── app/
│   │   ├── api/             routers and dependency wiring (transport)
│   │   ├── core/            config, logging, security, telemetry, Celery
│   │   ├── db/              SQLAlchemy models and session, Redis pool
│   │   ├── middleware/      correlation ID, rate limiter, security headers
│   │   ├── schemas/         Pydantic contracts — the public API surface
│   │   ├── services/        business logic, framework-agnostic
│   │   └── tests/           unit + integration (testcontainers)
│   ├── alembic/             migrations
│   └── Dockerfile           multi-stage, non-root, no build toolchain at runtime
├── frontend/                React + TypeScript + Vite
├── docker/                  docker-compose.yml, nginx.conf
├── k8s/helm/urlshortener/   Helm chart (+ staging and production values)
├── terraform/               VPC, EKS, RDS, ElastiCache, IAM, ECR
├── monitoring/              Prometheus, Grafana, alerts, OTel collector
├── scripts/                 k6 load test, smoke test
├── contracts/               consumer-driven contract for the analytics API
└── docs/                    ADRs, C4 diagrams, runbook
```

Dependencies flow strictly inward: `api → services → db`. Nothing in `services/`
imports from `api/`, which is what makes the service layer testable without an
HTTP stack — and reusable from the Celery worker, which never loads FastAPI at
all.

---

## Local development

### With Docker (recommended)

```bash
make up          # start everything
make logs        # follow the API and worker logs
make smoke       # verify end to end
make down        # stop
make clean       # stop and delete the data volumes
```

Add the observability stack:

```bash
make up-obs
# Jaeger      http://localhost:16686
# Prometheus  http://localhost:9090
# Grafana     http://localhost:3000  (admin/admin)
```

### Without Docker

```bash
# Backend
cd backend
poetry install
poetry run alembic upgrade head
poetry run uvicorn app.main:app --reload

# Frontend (a separate terminal)
cd frontend
npm install
npm run dev      # http://localhost:5173, proxies /api to :8000
```

You still need PostgreSQL and Redis running somewhere; point `DATABASE_URL` and
`REDIS_URL` at them.

---

## Testing

```bash
make backend-test         # full suite (needs Docker)
make backend-test-unit    # unit tests only, no Docker
make frontend-test
make check                # everything CI runs
```

### How the tests are built

**Real infrastructure, disposable.** Integration tests run against genuine
PostgreSQL and Redis containers via `testcontainers`. Mocking a database means
testing your mock, and the interesting bugs here live in SQL semantics, unique
constraint races, index behaviour and Redis TTLs — none of which a stub
reproduces. See [ADR-009](docs/ADR.md#adr-009-testcontainers-instead-of-mocks).

Cost is controlled by scope: containers start **once per session**; per-test
isolation is `TRUNCATE ... RESTART IDENTITY CASCADE` plus `FLUSHDB`, which takes
milliseconds.

The fixture runs `alembic upgrade head` rather than `create_all`, so **the
migration chain is validated on every test run**.

| File | Covers |
|------|--------|
| `test_links.py` | Sanitiser and code generation (unit) · creation, 409 on a duplicate alias, the concurrent-claim race |
| `test_redirect.py` | 301 and headers · cache population, hits, negative caching · behaviour with Redis down · click dispatch |
| `test_analytics.py` | Auth (including timing and oracle properties) · ordering, limit, the 24h window boundary · end-to-end via real redirects |
| `test_middleware.py` | Correlation IDs (including hostile inbound values) · security headers · CORS · rate limits, including proxy-header spoofing |
| `test_performance.py` | Micro-benchmarks · N+1 guards · SLO/threshold consistency |
| `test_contract_analytics.py` | Consumer-driven contract verification |

A few tests worth reading as documentation of intent:

* `test_concurrent_alias_claims_produce_exactly_one_winner` — four simultaneous
  requests for the same alias; exactly one 201 and three 409s. This is the test
  that proves the optimistic-insert design is correct.
* `test_redirect_still_works_when_redis_is_down` — the whole cache layer fails
  and the service keeps redirecting.
* `test_spoofed_forwarded_for_cannot_escape_the_bucket` — the rate limiter
  cannot be bypassed by prepending fake `X-Forwarded-For` hops.

### Load testing

```bash
k6 run scripts/load-test.js
k6 run -e SCENARIO=spike scripts/load-test.js
k6 run -e BASE_URL=https://staging.sho.rt -e API_KEY=... scripts/load-test.js
```

The traffic mix is realistic — roughly one link created per thousand redirects —
and the access pattern is skewed 80/20, which is what makes the cache hit ratio
in the results meaningful. Thresholds are the SLOs, and a backend test asserts
the two stay in sync.

---

## Security

| Control | Where |
|---------|-------|
| Strict input validation | Pydantic `AnyHttpUrl`, anchored alias pattern |
| XSS-proof aliases | Strip tags → strict `^[a-zA-Z0-9-]+$` allowlist (`core/security.py`) |
| SSRF / open-redirect guard | Private and loopback destinations refused; optional DNS resolution |
| SQL injection | SQLAlchemy expression language only; no raw SQL or interpolation anywhere |
| Security headers | CSP, HSTS, `nosniff`, `frame-ancestors`, `Permissions-Policy` |
| CORS | Explicit origin allowlist, never `*` |
| Rate limiting | Redis sliding window, separate read/write budgets, per trusted-proxy-aware client IP |
| Admin auth | `X-API-Key` compared with `hmac.compare_digest`; identical 401 for missing and wrong |
| Secrets | Environment only; validated at startup; AWS Secrets Manager in production |
| PII | Client IPs stored only as a salted BLAKE2b digest |
| Log hygiene | Anything key-like is redacted by a structlog processor |
| Containers | Non-root, read-only root filesystem, all capabilities dropped, `seccomp: RuntimeDefault` |
| Network | NetworkPolicy default-deny; the database has no internet route at all |
| Supply chain | `pip-audit`, `npm audit`, Trivy on filesystem and image, SBOM, cosign signing |
| Cloud | IMDSv2 required with hop limit 1; IAM scoped to specific secret ARNs |

**The application refuses to start** with an insecure production configuration —
a placeholder API key, `DEBUG=true`, a wildcard CORS origin, a non-HTTPS base
URL. A crash-loop is a much better failure mode than a silent security hole. See
`_validate_production_hardening` in `backend/app/core/config.py`.

---

## Observability

### Metrics

Standard RED metrics from `prometheus-fastapi-instrumentator`, plus the domain
signals that actually drive the SLOs:

| Metric | Why it exists |
|--------|---------------|
| `urlshortener_cache_operations_total{operation,result}` | **The most predictive metric for this service.** It degrades before latency does |
| `urlshortener_redirects_total{outcome}` | hit vs miss — a miss majority means enumeration |
| `urlshortener_redirect_resolution_seconds{source}` | Proves the cache is earning its keep |
| `urlshortener_click_events_dispatched_total{status}` | Silent analytics loss is the classic fire-and-forget failure |
| `urlshortener_rate_limit_decisions_total{decision,scope}` | `failed_open` means the limiter is blind |
| `urlshortener_short_code_collisions_total` | Early warning that the keyspace is saturating |

Never labelled by `short_code` — one time series per link would melt the TSDB.

### Logs

Structured JSON via structlog. Every line carries `request_id`, and `trace_id` /
`span_id` when a trace is active, which is what turns "logs" into "the story of
one request":

```json
{
  "event": "redirect_served",
  "short_code": "aB3xY7z",
  "source": "cache",
  "cache_hit": true,
  "request_id": "0f9d0b6a-1f0a-4a3a-9d1e-2e2f3a4b5c6d",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "level": "info",
  "timestamp": "2026-07-25T10:15:00.123Z"
}
```

Follow one request across the API, the worker and the database:

```bash
kubectl logs -l app.kubernetes.io/instance=urlshortener --tail=10000 \
  | jq 'select(.request_id == "0f9d0b6a-1f0a-4a3a-9d1e-2e2f3a4b5c6d")'
```

### Tracing

OpenTelemetry auto-instrumentation for FastAPI, SQLAlchemy, asyncpg, Redis and
Celery, exported over OTLP/HTTP to a collector. The collector does **tail**
sampling — 100% of errors and slow traces, 10% of the rest — because head
sampling discards the interesting traces at exactly the same rate as the boring
ones.

### Alerts

Alerts fire on symptoms, and every one links to a specific section of
[docs/runbook.md](docs/runbook.md). An alert with no documented response is
noise that people learn to ignore.

| Alert | Threshold |
|-------|-----------|
| `UrlShortenerHigh5xxRate` | > 1% for 5m |
| `UrlShortenerP95LatencyHigh` | > 200ms for 10m |
| `UrlShortenerCacheHitRateLow` | < 80% for 10m — **fires before the latency alert does** |
| `UrlShortenerRateLimiterFailingOpen` | any, for 5m |
| `UrlShortener404Storm` | > 50% misses for 15m |

---

## Deployment

### Kubernetes

```bash
helm upgrade --install urlshortener k8s/helm/urlshortener \
  --namespace urlshortener --create-namespace \
  --values k8s/helm/urlshortener/values-production.yaml \
  --set global.imageTag="$RELEASE_SHA" \
  --atomic --wait --timeout 15m
```

What the chart gives you:

* **Migrations as a pre-upgrade hook** — once per release, before any new pod
  starts. The API containers run with `RUN_MIGRATIONS=false`, because with N
  replicas per-pod migrations race each other.
* **Probes that mean different things.** Liveness touches no dependency (or a
  Redis outage would restart every healthy pod); readiness checks PostgreSQL and
  Redis, so a degraded pod leaves the Service endpoints and rejoins on its own.
* **`preStop` sleep before shutdown** — endpoint removal is eventually
  consistent, and this is what removes the 502 burst from every rollout.
* **Independent HPAs** for the API (CPU/RPS) and the worker (queue depth via
  KEDA).
* **ConfigMap checksums as pod annotations**, so a config-only change actually
  restarts the pods instead of silently doing nothing.
* **PodDisruptionBudgets**, so a node drain cannot take every replica at once.

### Infrastructure

```bash
cd terraform
terraform init \
  -backend-config="bucket=urlshortener-tfstate" \
  -backend-config="key=production/terraform.tfstate" \
  -backend-config="region=eu-west-1"

terraform plan -var-file=environments/production.tfvars
terraform apply -var-file=environments/production.tfvars

# Wire the chart to what was just created
helm upgrade --install urlshortener k8s/helm/urlshortener \
  $(terraform output -raw helm_values_overrides)
```

Provisions a 3-AZ VPC, EKS with Bottlerocket nodes and IMDSv2 enforced, RDS
PostgreSQL Multi-AZ in isolated database subnets, ElastiCache Redis with TLS,
ECR with immutable tags, and IAM roles scoped to specific secret ARNs.

**No credential is ever typed by a human.** Every password is generated by
Terraform and stored in Secrets Manager; the outputs expose ARNs, never values.

### Pipeline

```
push → lint · types · audit  (parallel, ~40s)
     → tests (testcontainers)
     → build, scan, sign, SBOM
     → push to ghcr.io
     → deploy to staging (automatic)
     → smoke test
     → deploy to production (required reviewers)
```

The **same artifact** is promoted from staging to production, referenced by
commit SHA. Rebuilding for production would mean shipping something that was
never tested.

---

## Documentation

| Document | Contents |
|----------|----------|
| [docs/learning-runbook.md](docs/learning-runbook.md) | **Start here to learn the system.** A guided tour of AWS, Kubernetes, Helm, ECR, CI/CD, observability and Cloudflare, with commands you run yourself |
| [docs/local-runbook.md](docs/local-runbook.md) | The same tour on a laptop — Docker Compose (with the full Grafana/Prometheus/Jaeger stack) or a real Kubernetes cluster via kind and the actual Helm chart |
| [docs/ADR.md](docs/ADR.md) | Ten decision records — context, alternatives seriously considered, and the cost accepted |
| [docs/C4-diagrams.md](docs/C4-diagrams.md) | Context, container, component, sequence and deployment diagrams |
| [docs/runbook.md](docs/runbook.md) | Incident procedures: every alert, every failure mode, the exact commands |

---

## Known limitations

Stated plainly, because a README that claims no weaknesses is not describing a
real system.

* **`click_events` grows without bound.** Partitioning, hourly rollups and cold
  storage are designed but not implemented — see
  [ADR-001](docs/ADR.md#adr-001-postgresql-as-the-system-of-record).
* **301 responses make repeat clicks invisible.** Browser-cached redirects never
  reach us, so click counts systematically undercount
  ([ADR-006](docs/ADR.md#adr-006-301-permanent-redirects)).
* **Click events are lost if Redis loses its queue.** Deliberate: analytics are
  not billing data ([ADR-003](docs/ADR.md#adr-003-celery-for-asynchronous-click-processing)).
* **`acks_late` gives at-least-once delivery**, so a worker crash between the
  write and the ack duplicates a click. Fine for approximate counts.
* **A single shared admin key** — no per-user attribution, and rotation logs
  everyone out ([ADR-007](docs/ADR.md#adr-007-a-static-admin-api-key-for-analytics)).
* **No cache stampede protection.** A very popular key expiring under load sends
  a burst to PostgreSQL.
* **Per-IP rate limiting is blunt** — it penalises shared NATs and does nothing
  against a distributed attacker.
* **No link expiry job.** The `expires_at` column is respected on read but
  nothing cleans up expired rows.
* **`poetry.lock` is not committed** (`package-lock.json` is). Until it is, the
  backend image resolves dependencies at build time, so two builds of the same
  commit can differ. Generate it with `cd backend && poetry lock` and commit the
  result; the Dockerfile warns while it is missing.

---

## Contributing

```bash
make check    # run everything CI will run, before you push
```

* Conventional Commits.
* A migration must have a real `downgrade()` — see `backend/alembic/README`.
* New behaviour needs a test; new failure modes need a runbook section.
* An architectural decision needs an ADR, including the cost you accepted.

---

## License

MIT — see [LICENSE](LICENSE).
