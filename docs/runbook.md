# Runbook

Operational procedures for the URL shortener. Written to be followed at 3am by
someone who did not build it.

Every alert in `monitoring/alerting-rules.yml` links to a section here. If you
add an alert without a section, you have added noise.

---

## Quick reference

```bash
# Environment
NAMESPACE=urlshortener            # or urlshortener-staging
aws eks update-kubeconfig --region eu-west-1 --name urlshortener-production

# Is it up?
kubectl -n $NAMESPACE get pods
curl -sf https://sho.rt/health/ready | jq

# What changed?
helm history urlshortener -n $NAMESPACE
kubectl -n $NAMESPACE rollout history deployment/urlshortener-backend

# Undo the last deploy
helm rollback urlshortener 0 -n $NAMESPACE --wait

# Logs (structured JSON — pipe through jq)
kubectl -n $NAMESPACE logs -l app.kubernetes.io/component=backend --tail=200 -f | jq -r '"\(.timestamp) \(.level) \(.event) \(.request_id // "-")"'

# Follow one request across every service
kubectl -n $NAMESPACE logs -l app.kubernetes.io/instance=urlshortener --tail=10000 | jq 'select(.request_id == "PASTE-ID-HERE")'
```

### Severity and response

| Severity | Meaning | Response |
|----------|---------|----------|
| **Critical** | Redirects failing, or link creation down | Page. Mitigate first, diagnose second. |
| **Warning** | Degraded: latency, cache, analytics lag | Investigate within the hour. |
| **Info** | Worth knowing, not worth waking for | Next working day. |

**The first question in any incident is always "what changed?"** — check
`helm history` and the deploy annotations on the Grafana dashboard before
theorising.

---

## API is down

**Alert:** `UrlShortenerApiDown`

### Triage

```bash
kubectl -n $NAMESPACE get pods -l app.kubernetes.io/component=backend
kubectl -n $NAMESPACE describe pod <pod>
kubectl -n $NAMESPACE logs <pod> --previous   # logs from the crashed container
kubectl -n $NAMESPACE get events --sort-by=.lastTimestamp | tail -30
```

### Common causes, most likely first

**A bad deploy.** Check `helm history urlshortener -n $NAMESPACE`. If the most
recent revision is minutes old, roll back first and diagnose afterwards:

```bash
helm rollback urlshortener 0 -n $NAMESPACE --wait --timeout 10m
```

**A configuration error crash-loop.** The application refuses to start with an
insecure production configuration (see `_validate_production_hardening` in
`app/core/config.py`) — this is deliberate. The log line names the exact
problem:

```bash
kubectl -n $NAMESPACE logs <pod> | grep -i "refusing to start"
```

Fix the ConfigMap or Secret and roll the deployment.

**Image pull failure.** `describe pod` shows `ErrImagePull` or
`ImagePullBackOff`. Either the tag does not exist (a typo in the deploy input)
or the pull secret expired.

**Node pressure.** `kubectl get nodes` and check `describe node` for
`MemoryPressure` / `DiskPressure`. Pods being evicted en masse points at the
node, not the application.

### Mitigation while diagnosing

```bash
# Scale up, in case this is capacity rather than a defect
kubectl -n $NAMESPACE scale deployment/urlshortener-backend --replicas=10
```

---

## Elevated 5xx rate

**Alert:** `UrlShortenerHigh5xxRate`

### Find the failing requests

```bash
kubectl -n $NAMESPACE logs -l app.kubernetes.io/component=backend --tail=5000 \
  | jq 'select(.level == "error")' | head -50
```

Every error carries a `request_id`. Take one and follow it:

```bash
kubectl -n $NAMESPACE logs -l app.kubernetes.io/instance=urlshortener --tail=20000 \
  | jq 'select(.request_id == "<id>")'
```

Then find its trace in Grafana/Tempo by `trace_id` — the log line carries it.

### Which endpoint?

```promql
sum by (handler, status) (rate(http_requests_total{status=~"5..", namespace="urlshortener"}[5m]))
```

* **All endpoints failing** → a shared dependency. Go to
  [Dependency outage](#dependency-outage).
* **Only `/api/links`** → likely the database write path, or short-code
  exhaustion ([see below](#short-code-keyspace-saturation)).
* **Only `/{short_code}`** → the cache or the read path.
* **Only `/api/analytics`** → the aggregate query is timing out. Check for a
  missing index or a `click_events` table that has outgrown it.

### If it started with a deploy

Roll back. Do not debug forwards on production during an incident:

```bash
helm rollback urlshortener 0 -n $NAMESPACE --wait
```

---

## Latency regression

**Alert:** `UrlShortenerP95LatencyHigh` / `UrlShortenerP99LatencyHigh`

### Check the cache hit ratio FIRST

For this service, latency almost always follows the cache. Open the Grafana
dashboard, "Cache hit ratio" tile:

```promql
sum(rate(urlshortener_cache_operations_total{result="hit"}[5m]))
  / clamp_min(sum(rate(urlshortener_cache_operations_total{operation="lookup"}[5m])), 0.001)
```

If it is below ~0.8 the cause is the cache, not the code — go to
[Cache hit rate drop](#cache-hit-rate-drop).

### If the cache is healthy

**Is the database slow?**

```sql
-- Connect via a debug pod, then:
SELECT query, calls, mean_exec_time, max_exec_time
FROM pg_stat_statements
ORDER BY mean_exec_time DESC
LIMIT 10;

-- Anything holding a lock?
SELECT pid, state, wait_event_type, wait_event, query_start, left(query, 100)
FROM pg_stat_activity
WHERE state != 'idle'
ORDER BY query_start;
```

**Is the connection pool saturated?** In-flight requests climbing while
throughput stays flat is the signature:

```promql
sum(http_requests_inprogress{namespace="urlshortener"})
```

If so, raise `DATABASE_POOL_SIZE` — but check `max_connections` on RDS first:
`replicas × (pool_size + max_overflow)` must stay comfortably under it.

**Is a single pod slow?** Break the percentile down per pod. One bad node
produces exactly this pattern:

```promql
histogram_quantile(0.95, sum by (le, pod) (rate(http_request_duration_seconds_bucket[5m])))
```

Delete the outlier pod; Kubernetes replaces it.

### Mitigation

```bash
kubectl -n $NAMESPACE scale deployment/urlshortener-backend --replicas=20
```

---

## Cache hit rate drop

**Alert:** `UrlShortenerCacheHitRateLow`

This alert deliberately fires *before* the latency alert would. The cache is the
leading indicator for this service.

### Diagnose

```bash
# Is Redis reachable and how full is it?
kubectl -n $NAMESPACE run redis-cli --rm -it --restart=Never --image=redis:7-alpine -- \
  redis-cli -h <redis-host> INFO stats

kubectl -n $NAMESPACE run redis-cli --rm -it --restart=Never --image=redis:7-alpine -- \
  redis-cli -h <redis-host> INFO memory
```

Look at `evicted_keys`, `keyspace_hits`, `keyspace_misses` and
`used_memory` versus `maxmemory`.

### Causes, in order of likelihood

**Redis was restarted or failed over.** The cache is cold and refills on its
own. Expect recovery within minutes as traffic re-warms it. **No action** — but
confirm the hit ratio is climbing, not flat.

**Eviction pressure.** `evicted_keys` is rising. Either raise `maxmemory` (scale
the ElastiCache node) or shorten `CACHE_TTL_SECONDS`. Verify the policy is
`volatile-lru`:

```bash
redis-cli -h <redis-host> CONFIG GET maxmemory-policy
```

> **If this returns `allkeys-lru`, that is a serious misconfiguration.**
> Redis holds the Celery broker queue in db 1, and `allkeys-lru` will evict
> queued click events. Fix it immediately.

**Short-code enumeration.** A scanner generating unique misses. Check the
redirect outcome split:

```promql
sum by (outcome) (rate(urlshortener_redirects_total[5m]))
```

Negative caching already absorbs most of the database load. If it is severe, go
to [Short-code enumeration](#short-code-enumeration).

**The TTL was lowered.** Check the ConfigMap against the previous release.

---

## Redis outage

**Alerts:** `UrlShortenerCacheErrors`, `UrlShortenerRateLimiterFailingOpen`

### What is happening

**The service is still up.** By design:

* Cache lookups fail open → every redirect goes to PostgreSQL. Slower, correct.
* The rate limiter fails open → **there is effectively no rate limiting**.
* Celery cannot publish → **click events are being lost**, silently, for the
  duration.

The second and third points are why this is urgent even though users are still
being redirected.

### Immediate actions

1. **Watch the database.** It is now taking 100% of redirect reads:
   ```promql
   sum(rate(urlshortener_redirects_total[1m]))
   ```
   Scale the API out to spread the connection load, and be ready to scale RDS.

2. **Consider edge rate limiting** while the application limiter is blind:
   ```bash
   kubectl -n $NAMESPACE annotate ingress urlshortener \
     nginx.ingress.kubernetes.io/limit-rps=50 --overwrite
   ```

3. **Restore Redis.**
   ```bash
   aws elasticache describe-replication-groups --replication-group-id urlshortener-production
   aws elasticache describe-events --duration 60
   ```

### After recovery

The cache re-warms automatically. Click events lost during the outage are
**unrecoverable** — this is the documented trade-off in
[ADR-003](ADR.md#adr-003-celery-for-asynchronous-click-processing). Note the
window in the incident report so the analytics gap is explainable.

---

## Dependency outage

**Alert:** `UrlShortenerDependencyDown`

```bash
# What does the application itself think?
kubectl -n $NAMESPACE exec deploy/urlshortener-backend -- \
  python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health/ready').read().decode())"
```

The response names each dependency, whether it is healthy, and its latency.

### If PostgreSQL is the failing dependency

```bash
aws rds describe-db-instances --db-instance-identifier urlshortener-production \
  --query 'DBInstances[0].[DBInstanceStatus,MultiAZ,Endpoint.Address]'
aws rds describe-events --source-identifier urlshortener-production \
  --source-type db-instance --duration 60
```

A Multi-AZ failover takes roughly 60–120 seconds and is self-healing —
`pool_pre_ping` means pods recover without a restart. If it lasts longer, check
`max_connections`:

```sql
SELECT count(*), state FROM pg_stat_activity GROUP BY state;
SHOW max_connections;
```

Connection exhaustion presents identically to an outage. If that is the cause,
scale the API *down* temporarily — counter-intuitive, but fewer pods means fewer
connections.

---

## Click events are not appearing in analytics

**Alert:** `UrlShortenerClickEventsDropped`

Analytics lag by a second or two normally. Minutes means the pipeline is broken.

### Where in the pipeline?

```promql
# Is the API publishing?
sum by (status) (rate(urlshortener_click_events_dispatched_total[5m]))

# Is the worker consuming?
sum by (status) (rate(urlshortener_click_events_persisted_total[5m]))
```

* **Dispatched but not persisted** → the worker is behind or broken.
* **Dispatch failing** → the broker is unreachable. See
  [Redis outage](#redis-outage).
* **Both healthy but the dashboard is stale** → the analytics response is cached
  for 30 seconds. Wait, or flush it (below).

### Check the queue depth

```bash
kubectl -n $NAMESPACE run redis-cli --rm -it --restart=Never --image=redis:7-alpine -- \
  redis-cli -h <redis-host> -n 1 LLEN clicks
```

A growing number means the workers cannot keep up.

### Check the workers

```bash
kubectl -n $NAMESPACE get pods -l app.kubernetes.io/component=worker
kubectl -n $NAMESPACE logs -l app.kubernetes.io/component=worker --tail=200 | jq

# Ask the workers directly
kubectl -n $NAMESPACE exec deploy/urlshortener-worker -- \
  celery --app app.core.celery_app.celery_app inspect active
kubectl -n $NAMESPACE exec deploy/urlshortener-worker -- \
  celery --app app.core.celery_app.celery_app inspect stats
```

### Restart the workers

Safe at any time: `acks_late` means in-flight tasks are re-delivered rather than
lost.

```bash
kubectl -n $NAMESPACE rollout restart deployment/urlshortener-worker
kubectl -n $NAMESPACE rollout status deployment/urlshortener-worker
```

### Scale the workers

```bash
kubectl -n $NAMESPACE scale deployment/urlshortener-worker --replicas=10

# Or raise per-pod concurrency (watch the database connection count —
# total connections = replicas × concurrency)
helm upgrade urlshortener k8s/helm/urlshortener -n $NAMESPACE --reuse-values \
  --set worker.concurrency=8
```

---

## Flushing the cache

**Do not run `FLUSHALL`.** Redis holds the Celery broker in db 1 and results in
db 2; flushing everything destroys queued click events.

### Flush one link

```bash
kubectl -n $NAMESPACE run redis-cli --rm -it --restart=Never --image=redis:7-alpine -- \
  redis-cli -h <redis-host> -n 0 DEL "link:aB3xY7z"
```

### Flush the analytics cache only

```bash
redis-cli -h <redis-host> -n 0 --scan --pattern 'analytics:*' | xargs -r redis-cli -h <redis-host> -n 0 DEL
```

### Flush every link cache entry (last resort)

Expect a latency spike while it re-warms — every redirect goes to PostgreSQL
until it does.

```bash
# SCAN, never KEYS: KEYS blocks the whole Redis instance for the duration,
# which on a large keyspace is an outage in itself.
redis-cli -h <redis-host> -n 0 --scan --pattern 'link:*' | xargs -r -n 500 redis-cli -h <redis-host> -n 0 DEL
```

If you truly must flush the cache database, `FLUSHDB` against **db 0 only**:

```bash
redis-cli -h <redis-host> -n 0 FLUSHDB   # db 0 = cache + rate-limit windows
```

---

## Scaling

### Scale the API

```bash
# Immediate
kubectl -n $NAMESPACE scale deployment/urlshortener-backend --replicas=20

# Change the HPA bounds (survives the next deploy; the manual scale above does not)
helm upgrade urlshortener k8s/helm/urlshortener -n $NAMESPACE --reuse-values \
  --set backend.autoscaling.minReplicas=8 \
  --set backend.autoscaling.maxReplicas=60
```

**Watch the database connection count as you scale.** Each pod holds
`pool_size + max_overflow` connections. Twenty pods × 20 connections = 400,
which exceeds a `db.t4g.small`'s limit. If you are scaling past that, put
PgBouncer in front of RDS rather than raising `max_connections`.

### Scale the workers

Independent of the API — that is the point of the separation. Scale on queue
depth, not CPU.

### Scale the database

```bash
# Vertical (causes a failover, ~60-120s)
aws rds modify-db-instance --db-instance-identifier urlshortener-production \
  --db-instance-class db.r6g.xlarge --apply-immediately

# Add a read replica (the analytics query is the natural candidate to move)
aws rds create-db-instance-read-replica \
  --db-instance-identifier urlshortener-production-replica \
  --source-db-instance-identifier urlshortener-production
```

---

## Traffic spike

**Alert:** `UrlShortenerHighTrafficSpike`

Usually a link going viral — which is a good problem — or an attack.

### Distinguish them

```promql
# Concentrated on one code, or spread across many?
sum by (outcome) (rate(urlshortener_redirects_total[5m]))
```

A high **hit** rate concentrated in time = viral. A high **miss** rate =
enumeration; go to [Short-code enumeration](#short-code-enumeration).

### If it is legitimate

The system is designed for this: cached redirects are cheap and the HPA scales
on load. Verify it is keeping up:

```bash
kubectl -n $NAMESPACE get hpa
kubectl -n $NAMESPACE top pods
```

Pre-scale if a larger peak is expected — the HPA reacts in ~30s, which is fast
but not instant.

---

## Short-code enumeration

**Alert:** `UrlShortener404Storm`

Someone is walking the keyspace looking for links.

### Assess

```promql
sum(rate(urlshortener_redirects_total{outcome="miss"}[5m]))
  / clamp_min(sum(rate(urlshortener_redirects_total[5m])), 0.001)
```

Negative caching already prevents most of this from reaching PostgreSQL, so the
database is probably fine. The concern is bandwidth and the (small) chance of
finding a real link.

### Identify the source

```bash
kubectl -n $NAMESPACE logs -l app.kubernetes.io/component=backend --tail=20000 \
  | jq -r 'select(.event == "redirect_served" or .event == "domain_error") | .client_ip' \
  | sort | uniq -c | sort -rn | head -20
```

### Block it

```bash
# At the ingress
kubectl -n $NAMESPACE annotate ingress urlshortener \
  nginx.ingress.kubernetes.io/denylist-source-range="203.0.113.42/32" --overwrite

# Or tighten the global read limit temporarily
helm upgrade urlshortener k8s/helm/urlshortener -n $NAMESPACE --reuse-values \
  --set config.rateLimitRequests=60
```

For a distributed source, a WAF rate rule at CloudFront is the right layer.

---

## Short-code keyspace saturation

**Alerts:** `UrlShortenerShortCodeCollisions` (info),
`UrlShortenerCodeGenerationExhausted` (critical)

Random 7-character codes collide more often as the table fills. Collisions are
retried transparently; exhaustion is not.

### Fix

Increase the code length. Existing links are unaffected — only newly generated
codes get longer:

```bash
helm upgrade urlshortener k8s/helm/urlshortener -n $NAMESPACE --reuse-values \
  --set config.shortCodeLength=8
```

Each additional character multiplies the keyspace by 62.

### Emergency mitigation

If creation is actively failing, raise the retry count as well:

```bash
kubectl -n $NAMESPACE set env deployment/urlshortener-backend SHORT_CODE_MAX_ATTEMPTS=10
```

---

## Pod crash loop

**Alert:** `UrlShortenerPodCrashLooping`

```bash
kubectl -n $NAMESPACE describe pod <pod>
kubectl -n $NAMESPACE logs <pod> --previous
```

### Read the exit code from `describe`

| Exit code | Meaning | Action |
|-----------|---------|--------|
| **137** | SIGKILL — almost always OOM | Raise the memory limit; check for a leak |
| **143** | SIGTERM — a normal shutdown reported as a crash | The termination grace period is too short for the graceful shutdown |
| **1** | An unhandled exception at startup | Read the log; usually configuration |
| **0** | The process exited cleanly but should not have | A bad command or entrypoint |

### If it is OOM

```bash
kubectl -n $NAMESPACE top pods
helm upgrade urlshortener k8s/helm/urlshortener -n $NAMESPACE --reuse-values \
  --set backend.resources.limits.memory=1Gi
```

### If it is a startup failure

The configuration validator produces an explicit message:

```bash
kubectl -n $NAMESPACE logs <pod> --previous | grep -A10 "Refusing to start"
```

---

## Rolling back a migration

**A Helm rollback reverts the application, not the database.** This is the most
dangerous asymmetry in the whole system and it is worth reading before you need
it.

### First: do you actually need to?

If migrations follow the expand/contract pattern (see
`backend/alembic/README`), the old application version still works against the
new schema. In that case **roll back the application only** and leave the schema
alone. That is the safe path and it should be the normal one.

### If the migration itself is the problem

```bash
# What is applied?
kubectl -n $NAMESPACE run alembic --rm -it --restart=Never \
  --image=ghcr.io/example-org/urlshortener-backend:<tag> \
  --env="DATABASE_URL=<url>" -- alembic current

# See exactly what a downgrade would run — do this before running it
kubectl -n $NAMESPACE run alembic --rm -it --restart=Never \
  --image=ghcr.io/example-org/urlshortener-backend:<tag> \
  --env="DATABASE_URL=<url>" -- alembic downgrade -1 --sql

# Then, if the SQL looks right
kubectl -n $NAMESPACE run alembic --rm -it --restart=Never \
  --image=ghcr.io/example-org/urlshortener-backend:<tag> \
  --env="DATABASE_URL=<url>" -- alembic downgrade -1
```

**A `downgrade()` that drops a column destroys the data in it.** If the
migration was destructive, a point-in-time restore is the only real recovery:

```bash
aws rds restore-db-instance-to-point-in-time \
  --source-db-instance-identifier urlshortener-production \
  --target-db-instance-identifier urlshortener-recovery \
  --restore-time 2026-07-25T10:00:00Z
```

Restore to a **new instance** and verify before repointing anything.

---

## Rotating the admin API key

The key is a single shared secret, so rotation logs every operator out at once.
Warn them first.

```bash
NEW_KEY=$(openssl rand -base64 48)

aws secretsmanager update-secret \
  --secret-id urlshortener/app-XXXX \
  --secret-string "$(aws secretsmanager get-secret-value --secret-id urlshortener/app-XXXX \
      --query SecretString --output text \
      | jq --arg k "$NEW_KEY" '.ADMIN_API_KEY = $k')"

# External Secrets Operator syncs within its refresh interval; force it:
kubectl -n $NAMESPACE annotate externalsecret urlshortener \
  force-sync="$(date +%s)" --overwrite

# The pods need a restart to pick up the new environment variable
kubectl -n $NAMESPACE rollout restart deployment/urlshortener-backend
```

Operators then re-enter the key in the dashboard. The frontend clears a rejected
key automatically on 401 and re-prompts, so nobody gets stuck.

---

## Suspected compromise

1. **Rotate every credential** — the admin key, the database password, the Redis
   auth token. Do not wait for confirmation of the breach.
2. **Preserve evidence before changing anything else:**
   ```bash
   kubectl -n $NAMESPACE logs -l app.kubernetes.io/instance=urlshortener \
     --since=24h > incident-logs.json
   ```
3. **Check for malicious links** — a compromised creation path is used for
   phishing:
   ```sql
   SELECT short_code, long_url, created_at, created_by_ip_hash
   FROM links
   WHERE created_at > now() - interval '24 hours'
   ORDER BY created_at DESC;
   ```
4. **Check the audit log** for cluster-level activity:
   ```bash
   aws logs filter-log-events \
     --log-group-name /aws/eks/urlshortener-production/cluster \
     --filter-pattern '{ $.verb = "create" || $.verb = "delete" }'
   ```
5. **Restrict the blast radius** — apply the NetworkPolicy if it is not already
   enforced, and narrow `cluster_endpoint_public_access_cidrs`.

---

## Deploying to AWS with your own domain

```bash
export CLOUDFLARE_API_TOKEN=...          # scoped to Zone:DNS:Edit on ONE zone
export APP_HOSTNAME=short.example.com

./scripts/aws/bootstrap-backend.sh eu-west-1   # once per account
./scripts/aws/deploy.sh eu-west-1

# ... verify ...

APP_HOSTNAME=short.example.com ./scripts/aws/teardown.sh eu-west-1
```

`deploy.sh` creates the DNS record **after** the load balancer exists (its
hostname cannot be known before then) and derives three settings from it. Each
one fails silently if you add a domain without it:

| Setting | Symptom if wrong |
|---------|------------------|
| `config.baseUrl` | Short links point at the raw ELB hostname, not your domain |
| `ingress.hosts[0].host` | Ingress matches on `Host`; requests 404 before reaching a pod |
| `config.trustedProxyHops` | With Cloudflare the chain is `<client>, <cf-edge>`. At 1 hop the app treats the **Cloudflare** address as the client, so every visitor shares one rate-limit bucket |

`teardown.sh` removes the record **first**, before its target stops existing.
AWS reuses ELB hostnames, so a dangling CNAME can eventually resolve to someone
else's load balancer.

### DNS management by hand

```bash
./scripts/aws/cloudflare-dns.sh get    short.example.com
./scripts/aws/cloudflare-dns.sh upsert short.example.com <lb-hostname-or-ip>
./scripts/aws/cloudflare-dns.sh delete short.example.com
```

Record type is chosen from the target: `A` for IPv4, `AAAA` for IPv6, `CNAME`
otherwise. Exit code `2` means "not configured" and is treated as a skip, not a
failure.

### Caveats

* **`Flexible` SSL leaves Cloudflare→origin unencrypted.** The orange cloud gives
  your users HTTPS with no certificate work on AWS, but the leg from Cloudflare
  to the load balancer is plain HTTP across the public internet. Acceptable for
  a test; use `Full (strict)` with a real certificate otherwise.
* **HSTS stays off.** If the orange cloud is later switched off while a browser
  holds an HSTS pin, that browser refuses to fall back to HTTP and the site is
  unreachable until the pin expires.
* **Cloudflare caches the 301s.** Redirects carry
  `Cache-Control: public, max-age=300, immutable`, so the edge serves them
  without touching the cluster — good for load, worse for click counts. See
  [ADR-006](ADR.md#adr-006-301-permanent-redirects). Add a Page Rule bypassing
  cache on short-code paths if you need accurate analytics.
* **For a long-lived cluster, use `external-dns` instead.** These scripts suit an
  ephemeral environment, where provisioning a Cloudflare token *into* a cluster
  you are about to delete would be worse. A permanent cluster wants continuous
  reconciliation: `--provider=cloudflare --registry=txt --policy=upsert-only`
  (start with `upsert-only`; `sync` can delete records it believes it owns).

---

## Local development

```bash
cp .env.example .env
docker compose up --build

# Ports
#   http://localhost:8080  the app (nginx: SPA + /api proxy + redirects)
#   http://localhost:8000  the API directly (/docs for Swagger)
#   127.0.0.1:5432         PostgreSQL
#   127.0.0.1:6379         Redis

# Observability stack
docker compose --profile observability up
#   http://localhost:16686  Jaeger
#   http://localhost:9090   Prometheus
#   http://localhost:3000   Grafana (admin/admin)

# Celery UI
docker compose --profile tools up
#   http://localhost:5555   Flower (admin/admin)
```

### Useful commands

```bash
# Backend tests (needs Docker for testcontainers)
cd backend && poetry run pytest -v

# Just the unit tests, no Docker
cd backend && poetry run pytest -m "not integration"

# A migration
cd backend && poetry run alembic revision --autogenerate -m "add something"
cd backend && poetry run alembic upgrade head

# Frontend
cd frontend && npm run dev      # Vite dev server on :5173, proxies to :8000
cd frontend && npm test

# Load test against the local stack
k6 run scripts/load-test.js

# Smoke test
./scripts/smoke-test.sh http://localhost:8080
```

---

## Escalation

| Situation | Who |
|-----------|-----|
| Application defect | Platform Engineering — `#urlshortener` |
| Cluster / node issues | Infrastructure — `#platform-infra` |
| RDS or ElastiCache | Infrastructure, then AWS Support |
| Security incident | Security — `#security-incidents`, immediately |

**Always attach:** the `request_id` of a failing request, the `trace_id`, the
`helm history` output, and the time window. Those four things turn a 40-minute
investigation into a 4-minute one.
