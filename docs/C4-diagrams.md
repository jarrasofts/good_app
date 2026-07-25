# C4 Architecture Diagrams

The [C4 model](https://c4model.com) describes a system at four zoom levels.
Levels 1–3 are here; level 4 (code) is the source itself and is not usefully
duplicated in a diagram.

All diagrams are Mermaid, so they render in GitHub, in most IDEs, and in the
docs site — and they diff as text in review, which a PNG does not.

---

## Level 1 — System Context

Who uses the system and what it depends on. This is the diagram you show
someone who has never seen the project.

```mermaid
C4Context
    title System Context — URL Shortener

    Person(visitor, "Link visitor", "Anyone who clicks a short link. Never authenticates; wants the redirect to be instant.")
    Person(creator, "Link creator", "Creates short links through the web UI or the API.")
    Person(operator, "Operator", "Internal. Views click analytics; holds the admin API key.")

    System(shortener, "URL Shortener", "Creates short links, serves redirects, and records click analytics.")

    System_Ext(destination, "Destination websites", "The arbitrary third-party URLs that links point at.")
    System_Ext(observability, "Observability platform", "Prometheus, Grafana, Jaeger/Tempo, log aggregation.")

    Rel(creator, shortener, "Creates short links", "HTTPS / JSON")
    Rel(visitor, shortener, "Follows a short link", "HTTPS")
    Rel(shortener, visitor, "301 redirect", "HTTPS")
    Rel(visitor, destination, "Lands on", "HTTPS")
    Rel(operator, shortener, "Views analytics", "HTTPS + X-API-Key")
    Rel(shortener, observability, "Metrics, traces, structured logs", "OTLP / Prometheus scrape")

    UpdateLayoutConfig($c4ShapeInRow="3", $c4BoundaryInRow="1")
```

**The point of this diagram:** the visitor is by far the highest-volume actor
and is the only one whose experience is latency-sensitive. Everything in the
architecture that looks like over-engineering (the cache, the queue, the
separate worker deployment) exists to keep that one path fast and available.

---

## Level 2 — Containers

The deployable units and how they communicate.

```mermaid
C4Container
    title Container Diagram — URL Shortener

    Person(visitor, "Link visitor")
    Person(creator, "Link creator")
    Person(operator, "Operator")

    System_Boundary(system, "URL Shortener") {
        Container(frontend, "Frontend", "React 18, TypeScript, Vite, nginx", "Serves the SPA. Also proxies /api and short-code paths to the API, so the browser only ever sees one origin.")
        Container(api, "API", "Python 3.12, FastAPI, uvicorn", "Creates links, serves redirects, exposes analytics. Stateless — every replica is interchangeable.")
        Container(worker, "Click worker", "Python 3.12, Celery (prefork)", "Consumes click events from the queue and writes them to PostgreSQL. Scaled independently of the API.")

        ContainerDb(postgres, "PostgreSQL 16", "Amazon RDS", "System of record: links and click_events.")
        ContainerDb(redis, "Redis 7", "Amazon ElastiCache", "db0 cache + rate-limit windows · db1 Celery broker · db2 Celery results.")
    }

    System_Ext(destination, "Destination websites")
    System_Ext(prometheus, "Prometheus / Grafana")
    System_Ext(tracing, "Jaeger / Tempo")

    Rel(creator, frontend, "Uses", "HTTPS")
    Rel(operator, frontend, "Uses", "HTTPS")
    Rel(visitor, frontend, "GET /{short_code}", "HTTPS")

    Rel(frontend, api, "Proxies /api/* and /{short_code}", "HTTP, in-cluster")
    Rel(api, visitor, "301 Location: <destination>", "HTTPS")
    Rel(visitor, destination, "Follows the redirect", "HTTPS")

    Rel(api, redis, "Cache-aside lookup; rate-limit window; publishes click tasks", "RESP, TLS")
    Rel(api, postgres, "Reads on cache miss; writes on link creation", "asyncpg, TLS")

    Rel(worker, redis, "Consumes click tasks", "RESP, TLS")
    Rel(worker, postgres, "INSERT INTO click_events", "psycopg2, TLS")

    Rel(prometheus, api, "Scrapes /metrics", "HTTP")
    Rel(api, tracing, "Exports spans", "OTLP/HTTP")
    Rel(worker, tracing, "Exports spans", "OTLP/HTTP")

    UpdateLayoutConfig($c4ShapeInRow="3", $c4BoundaryInRow="1")
```

### What the arrows tell you

* **The API never blocks on the worker.** The only edge from API to worker is
  through Redis, and publishing to it is best-effort.
* **The frontend has no route to PostgreSQL or Redis.** That is enforced, not
  just drawn — see the NetworkPolicy in the Helm chart.
* **Both the API and the worker talk to PostgreSQL,** but with different
  drivers and for opposite reasons: the API reads (rarely, on a cache miss), the
  worker writes (constantly).

---

## Level 3 — Components: the API container

```mermaid
C4Component
    title Component Diagram — API container

    Container_Boundary(api, "API") {
        Component(mw_correlation, "CorrelationIdMiddleware", "ASGI", "Mints or validates X-Request-Id and binds it to the logging context. Outermost, so even a failure below is correlated.")
        Component(mw_security, "SecurityHeadersMiddleware", "ASGI", "CSP, HSTS, nosniff, frame-ancestors. Applied to error responses too.")
        Component(mw_cors, "CORSMiddleware", "Starlette", "Explicit origin allowlist. Sits above the rate limiter so a 429 still carries CORS headers.")
        Component(mw_rate, "RateLimiterMiddleware", "ASGI + Redis Lua", "Sliding-window limit per client IP. Separate read and write budgets. Fails open.")

        Component(ep_links, "POST /api/links", "FastAPI route", "Validates and creates a short link.")
        Component(ep_redirect, "GET /{short_code}", "FastAPI route", "The hot path: resolve, 301, dispatch a click event.")
        Component(ep_analytics, "GET /api/analytics", "FastAPI route", "Top links by clicks. Requires the admin key.")
        Component(ep_health, "GET /health/*", "FastAPI route", "Liveness (no dependencies) and readiness (checks them).")

        Component(svc_link, "LinkService", "Python", "Code generation, cache-aside resolution, alias claiming.")
        Component(svc_analytics, "AnalyticsService", "Python", "The single windowed GROUP BY, plus a 30s result cache.")
        Component(security, "security", "Python", "Alias sanitiser, URL policy, constant-time key check, IP hashing.")

        Component(db, "SQLAlchemy async", "asyncpg", "Parameterised queries only.")
        Component(cache, "redis.asyncio", "RESP", "Connection pool with hard timeouts.")
        Component(dispatch, "dispatch_click_event", "Celery producer", "Publishes on a worker thread so the event loop never blocks.")
    }

    ContainerDb(postgres, "PostgreSQL")
    ContainerDb(redis, "Redis")

    Rel(mw_correlation, mw_security, "")
    Rel(mw_security, mw_cors, "")
    Rel(mw_cors, mw_rate, "")
    Rel(mw_rate, ep_redirect, "")
    Rel(mw_rate, ep_links, "")
    Rel(mw_rate, ep_analytics, "")

    Rel(ep_links, svc_link, "create_link()")
    Rel(ep_redirect, svc_link, "resolve()")
    Rel(ep_redirect, dispatch, "fire and forget")
    Rel(ep_analytics, svc_analytics, "top_links()")
    Rel(ep_analytics, security, "require_api_key()")
    Rel(ep_health, db, "SELECT 1")
    Rel(ep_health, cache, "PING")

    Rel(svc_link, security, "sanitize_alias(), validate_target_url()")
    Rel(svc_link, cache, "GET / SETEX")
    Rel(svc_link, db, "SELECT / INSERT")
    Rel(svc_analytics, db, "GROUP BY aggregate")
    Rel(svc_analytics, cache, "cached result")

    Rel(db, postgres, "TLS")
    Rel(cache, redis, "TLS")
    Rel(dispatch, redis, "LPUSH (broker)")

    UpdateLayoutConfig($c4ShapeInRow="4", $c4BoundaryInRow="1")
```

### Middleware order is load-bearing

Starlette applies `add_middleware` in reverse, so the **last one added is the
outermost**. The order above is not cosmetic:

* **CorrelationId outermost** — if it were inside, a failure in any middleware
  above it would produce an uncorrelated log line, which is exactly the log line
  you need during an incident.
* **CORS above the rate limiter** — otherwise a throttled browser client sees an
  opaque CORS error instead of a 429 it can act on.
* **Rate limiter innermost** — it is the cheapest thing that can reject a
  request, so it should run after the cheap header work and before any handler.

---

## Sequence — the redirect hot path

The most important interaction in the system.

```mermaid
sequenceDiagram
    autonumber
    actor V as Visitor
    participant N as nginx (frontend pod)
    participant A as API
    participant R as Redis
    participant Q as Celery broker
    participant W as Worker
    participant P as PostgreSQL

    V->>N: GET /aB3xY7z
    Note over N: A regex location matches the short-code<br/>shape and proxies to the API. `/analytics`<br/>is an exact match and stays with the SPA.
    N->>A: GET /aB3xY7z

    A->>R: GET link:aB3xY7z

    alt Cache hit (the overwhelmingly common case, >95%)
        R-->>A: https://example.com/destination
        Note over A: ~2ms total. PostgreSQL is not involved.
    else Cache miss
        R-->>A: (nil)
        A->>P: SELECT long_url FROM links WHERE short_code = $1
        P-->>A: https://example.com/destination
        A->>R: SETEX link:aB3xY7z 3600 <url>
        Note over A: ~15ms. The next request for this<br/>code takes the fast path above.
    else Unknown code
        R-->>A: (nil)
        A->>P: SELECT ...
        P-->>A: (no rows)
        A->>R: SETEX link:aB3xY7z 30 "\x00__miss__"
        A-->>V: 404
        Note over A,R: Negative caching: the second request<br/>for a non-existent code never reaches<br/>PostgreSQL. This is what absorbs scanners.
    end

    A->>Q: publish log_click_event(...)
    Note over A,Q: On a worker thread, so the event loop<br/>never blocks. If the broker is down we<br/>log, count it, and still redirect.

    A-->>N: 301 Location: https://example.com/destination<br/>Cache-Control: public, max-age=300, immutable
    N-->>V: 301
    V->>V: Browser follows the redirect

    Note over W: Asynchronous, off the user's critical path
    Q-->>W: deliver task
    W->>P: SELECT id FROM links WHERE short_code = $1
    W->>P: INSERT INTO click_events (...)
    W-->>Q: ack (acks_late — after the write succeeds)
```

**Read this diagram for what is *not* on the critical path:** the click write,
the worker, and (in the common case) PostgreSQL entirely. The visitor's request
touches one Redis key and returns.

---

## Sequence — link creation

```mermaid
sequenceDiagram
    autonumber
    actor C as Creator
    participant F as Frontend (React)
    participant N as nginx
    participant A as API
    participant P as PostgreSQL
    participant R as Redis

    C->>F: Submits a URL (and optionally an alias)
    F->>F: Client-side validation (UX only — the server re-validates)
    F->>N: POST /api/links
    N->>A: POST /api/links

    A->>R: rate-limit check (write budget, Lua sliding window)
    R-->>A: allowed, 19 remaining

    A->>A: Pydantic validation (AnyHttpUrl, alias pattern)
    A->>A: sanitize_alias() + validate_target_url()

    alt Custom alias
        A->>P: INSERT INTO links (short_code = 'summer-sale', ...)
        alt Unique violation
            P-->>A: IntegrityError
            A-->>C: 409 alias_taken
            Note over A,P: The unique index arbitrates, not a<br/>read-then-write check — so concurrent<br/>claims produce exactly one winner.
        else Accepted
            P-->>A: OK
        end
    else Generated code
        loop up to 5 attempts
            A->>A: generate_short_code() — CSPRNG base62
            A->>P: INSERT INTO links (...)
            alt Collision
                P-->>A: IntegrityError → retry, increment the collision metric
            else Accepted
                P-->>A: OK
            end
        end
    end

    A->>R: SETEX link:<code> 3600 <url>
    Note over A,R: Write-through: the link the user is<br/>about to paste somewhere is already<br/>cached, so its first click is a hit.

    A-->>C: 201 { short_code, short_url, long_url, created_at }
```

---

## Deployment view

```mermaid
graph TB
    subgraph internet["Internet"]
        users["Visitors · Creators · Operators"]
    end

    subgraph aws["AWS — VPC 10.0.0.0/16, 3 availability zones"]
        subgraph public["Public subnets"]
            alb["Ingress / ALB<br/>TLS termination"]
            nat["NAT gateways<br/>one per AZ"]
        end

        subgraph private["Private subnets — EKS nodes"]
            subgraph eks["EKS cluster"]
                fe["frontend<br/>Deployment · 3 replicas · nginx"]
                be["backend<br/>Deployment · HPA 4–50 · uvicorn"]
                wk["worker<br/>Deployment · KEDA 3–30 · celery"]
                job["migration Job<br/>Helm pre-upgrade hook"]
            end
            ec["ElastiCache Redis<br/>primary + replica, Multi-AZ"]
        end

        subgraph dbsubnet["Database subnets — no NAT, no internet route"]
            rds["RDS PostgreSQL 16<br/>Multi-AZ · PITR 30 days"]
        end
    end

    subgraph obs["Observability namespace"]
        prom["Prometheus"]
        graf["Grafana"]
        tempo["Tempo / Jaeger"]
    end

    users -->|HTTPS| alb
    alb -->|/api, /health| be
    alb -->|everything else| fe
    fe -->|"/api and /{code}"| be

    be --> ec
    be --> rds
    wk --> ec
    wk --> rds
    job --> rds

    be -.->|scrape /metrics| prom
    be -.->|OTLP spans| tempo
    wk -.->|OTLP spans| tempo
    prom --> graf

    private -.->|egress| nat
    nat -.-> internet

    classDef data fill:#e8f0fe,stroke:#4f46e5,stroke-width:2px
    classDef compute fill:#f0fdf4,stroke:#16a34a,stroke-width:2px
    classDef edge fill:#fef3c7,stroke:#d97706,stroke-width:2px
    class rds,ec data
    class fe,be,wk,job compute
    class alb,nat edge
```

### Security boundaries visible in this diagram

1. **RDS is in database subnets with no route to a NAT or internet gateway.** It
   is unreachable from outside the VPC by construction, not by firewall rule.
2. **Its security group accepts traffic only from the EKS node security group** —
   referenced by group ID, not by CIDR, so the rule stops being valid the moment
   an instance leaves the group.
3. **NetworkPolicies inside the cluster** mean the frontend pods have no route
   to PostgreSQL or Redis at all. A compromised frontend container can reach the
   API and nothing else.
4. **IMDSv2 is required with a hop limit of 1**, so a container cannot reach the
   instance metadata endpoint — the usual path from SSRF to IAM credentials.

---

## Data model

```mermaid
erDiagram
    LINKS ||--o{ CLICK_EVENTS : "generates"

    LINKS {
        bigint id PK "identity"
        varchar(32) short_code UK "unique index — the redirect lookup AND the concurrency guard"
        text long_url "destination"
        boolean is_custom "vanity alias vs generated"
        timestamptz created_at "server default now()"
        timestamptz expires_at "nullable = never expires"
        varchar(64) created_by_ip_hash "salted BLAKE2b, never a raw IP"
    }

    CLICK_EVENTS {
        bigint id PK
        bigint link_id FK "ON DELETE CASCADE"
        varchar(32) short_code "denormalised for incident triage"
        timestamptz occurred_at "indexed with link_id"
        text referrer "attacker-controlled, truncated"
        text user_agent "attacker-controlled, truncated"
        varchar(64) ip_hash "salted digest — no PII at rest"
    }
```

### Index rationale

| Index | Serves |
|-------|--------|
| `ix_links_short_code` (unique) | Every redirect lookup, and the uniqueness guarantee that makes optimistic insertion correct |
| `ix_click_events_occurred_at_link_id` | The analytics query: a range scan on `occurred_at` then grouping by `link_id`, satisfied from the index alone. Column order matters — the range-scanned column must come first |
| `ix_click_events_link_id_occurred_at` | "Everything about this one link, newest first" |
| `ix_links_created_at` | Administrative queries and future retention jobs |

`click_events` is append-only, never updated and never individually deleted,
which makes it a natural candidate for monthly partitioning once it grows — see
[ADR-001](ADR.md#adr-001-postgresql-as-the-system-of-record).
