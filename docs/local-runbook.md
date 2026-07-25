# Local runbook

How to run this system on a laptop, and what each way of running it will
actually teach you.

Its companion, [learning-runbook.md](learning-runbook.md), tours the deployed
AWS system. This one covers the two local parallels — and one of them shows you
*more* than the cloud deployment did, because the entire observability stack
only exists here.

Same rule as the other document: **run the command, then read the explanation.**
If a command does not behave as described, the document is wrong and deserves a
pull request.

---

## Which one do you want?

| | **A. Docker Compose** | **B. kind + Helm** |
|---|---|---|
| Time to first request | ~5 minutes | ~30 minutes |
| Difficulty | trivial | moderate |
| Teaches | the application, caching, the async pipeline, **all observability** | Kubernetes, Helm, probes, HPAs, rollbacks |
| Postgres / Redis | containers | in-cluster StatefulSets |
| Grafana / Prometheus / Jaeger | **yes** | no |
| Closest to production in | behaviour | mechanics |

Most days you want **A**. Reach for **B** when you specifically want to practise
Kubernetes and Helm, or to follow §3 and §4 of the other runbook against a
cluster you can safely break.

> **They both bind port 8080. Do not run both at once** — the second one to
> start will fail to bind, or worse, you will spend twenty minutes debugging an
> application that is answering from the other stack entirely.

---

# A. Docker Compose

## Start it

```bash
cp .env.example .env
make up-obs          # app + Postgres + Redis + OTel + Jaeger + Prometheus + Grafana + Flower
make ps
```

`make up` starts just the application; `up-obs` adds the observability stack.
`.env` sets `COMPOSE_FILE=docker/docker-compose.yml`, which is why a bare
`docker compose up` works from the repository root.

| URL | What | Notes |
|-----|------|-------|
| http://localhost:8080 | the app | nginx + the SPA |
| http://localhost:8080/analytics | dashboard | key: `local-dev-admin-key-change-me` |
| http://localhost:8000/docs | Swagger UI | the API directly, bypassing nginx |
| http://localhost:8000/metrics | Prometheus metrics | raw exposition format |
| http://localhost:3000 | **Grafana** | admin / admin |
| http://localhost:9090 | **Prometheus** | queries and alert rules |
| http://localhost:16686 | **Jaeger** | distributed traces |
| http://localhost:5555 | **Flower** | Celery queue and workers |

Verify the whole path in one command — the same script the deployment pipeline
ran against AWS:

```bash
make smoke
```

## Everyday commands

```bash
make logs            # follow application logs (structured JSON — pipe to jq)
make ps              # container status
make restart         # restart API and worker only
make shell-db        # psql into the local database
make shell-redis     # redis-cli into the cache
make shell-backend   # a shell inside the API container
make migrate         # apply migrations
make down            # stop, keep the data volumes
make clean           # stop AND delete the data volumes
```

## Experiment 1 — watch the cache do its job

The redirect path is cache-aside ([ADR-002](ADR.md)). Prove it rather than
believe it.

```bash
SHORT=$(curl -s -X POST localhost:8000/api/links \
  -H 'content-type: application/json' \
  -d '{"long_url":"https://example.com/cache-demo"}' \
  | python -c "import json,sys;print(json.load(sys.stdin)['short_code'])")

# the field is long_url. The API rejects unknown fields outright, so a typo
# fails loudly with a 422 instead of being silently ignored.

# first hit populates the cache, subsequent hits are served from it
for i in 1 2 3; do
  curl -s -o /dev/null -w "  %{http_code} in %{time_total}s\n" "localhost:8080/$SHORT"
done

# see the key
docker compose exec redis redis-cli --scan --pattern 'link:*'
```

Then in Prometheus (http://localhost:9090/graph):

```promql
rate(urlshortener_cache_operations_total{result="hit"}[5m])
  / rate(urlshortener_cache_operations_total[5m])
```

## Experiment 2 — negative caching

Unknown codes are cached too, so a scan for valid codes never reaches
PostgreSQL ([ADR-010](ADR.md)).

```bash
for i in $(seq 1 20); do curl -s -o /dev/null "localhost:8080/nope$i"; done
for i in $(seq 1 20); do curl -s -o /dev/null "localhost:8080/nope$i"; done  # again

# A miss is stored under the SAME `link:` prefix as a hit, with a sentinel
# value -- not under a separate keyspace. Worth knowing before you go hunting
# for a `missing:*` pattern that does not exist.
docker compose exec redis redis-cli --scan --pattern 'link:nope*' | head -3
docker compose exec redis redis-cli get "link:nope1" | cat -v   # ^@__miss__
```

The distinction is visible in the metrics, where a negative hit is its own
label value rather than being counted as a hit:

```promql
rate(urlshortener_cache_operations_total{result="negative"}[5m])
```

## Experiment 3 — the asynchronous click pipeline

The redirect returns *before* the click is recorded ([ADR-003](ADR.md)).

```bash
curl -s -o /dev/null -w "redirect returned in %{time_total}s\n" "localhost:8080/$SHORT"
docker compose logs celery_worker --tail 20 | grep -i click
```

Open **Flower** at http://localhost:5555 and watch the task arrive, execute and
complete. This is the clearest view of the queue you will get anywhere — there
is no Flower in the cloud deployment.

## Experiment 4 — rate limiting, and what happens when Redis dies

The limiter is a sliding window in Redis and it **fails open** on purpose
([ADR-008](ADR.md)): if the cache dies, the service keeps serving rather than
returning 429 to everybody.

```bash
# trip the limit
for i in $(seq 1 40); do
  curl -s -o /dev/null -w "%{http_code} " localhost:8000/api/links \
    -H 'content-type: application/json' -d '{"long_url":"https://example.com/x"}'
done; echo

# now kill Redis and confirm the service stays up
docker compose stop redis
curl -s -o /dev/null -w "with Redis down: %{http_code}\n" localhost:8080/health
docker compose start redis
```

Then look at the metric that tells you it happened — this is the one you would
alert on, because failing open is safe but must never be silent:

```promql
rate(urlshortener_rate_limit_decisions_total{decision="failed_open"}[5m])
```

## Observability, properly

### Grafana

http://localhost:3000 (admin/admin). The dashboard is provisioned from
[monitoring/grafana-dashboard.json](../monitoring/grafana-dashboard.json), and
the Prometheus datasource from
[monitoring/grafana-datasources.yml](../monitoring/grafana-datasources.yml) —
nothing to click through on first run.

Generate traffic first, or every panel is honestly empty:

```bash
make load-test       # k6
```

### Prometheus

http://localhost:9090. Useful starting queries:

```promql
# request rate by endpoint
sum by (handler) (rate(http_requests_total[1m]))

# p95 latency
histogram_quantile(0.95, sum by (le, handler) (rate(http_request_duration_seconds_bucket[5m])))

# clicks that never reached the queue
rate(urlshortener_click_events_dispatched_total{status="failed"}[5m])

# short-code collisions — should be nearly zero (ADR-005)
rate(urlshortener_short_code_collisions_total[30m])
```

Check **Status → Rules** to see the alerts loaded from
[monitoring/alerting-rules.yml](../monitoring/alerting-rules.yml). Read that
file: each alert documents *why it fires* and *what to do*, which most alert
definitions omit.

### Jaeger

http://localhost:16686. Select service `urlshortener-api`, find a
`POST /api/links` trace, and expand it — the PostgreSQL and Redis calls appear
as child spans with their own timings. This is the fastest way to answer "where
did the time actually go" for a single request.

### Following one request across everything

```bash
ID="learn-$(date +%s)"
curl -s -o /dev/null -H "X-Request-ID: $ID" localhost:8080/api/links \
  -H 'content-type: application/json' -d '{"long_url":"https://example.com/trace"}'
docker compose logs --no-log-prefix backend celery_worker | grep "$ID"
```

One identifier, both services. That is the whole point of the correlation-ID
middleware.

---

# B. kind + Helm

A real Kubernetes cluster in a container. Same chart, same templates, same
probes, same migration hook as EKS — everything AWS provided is replaced by
in-cluster StatefulSets.

## Prerequisites

Docker, `kubectl`, `helm`, and `kind`. Give Docker at least 4 GB.

```bash
# kind, if you do not have it (or: choco install kind / brew install kind)
curl -Lo ./kind.exe https://github.com/kubernetes-sigs/kind/releases/latest/download/kind-windows-amd64
```

## 1. A cluster that can do ingress

kind runs Kubernetes inside a container, so a host port must be mapped in or
nothing you type in a browser reaches it. Save as `kind-config.yaml`:

```yaml
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
name: urlshortener
nodes:
  - role: control-plane
    # ingress-nginx's kind manifest schedules onto a node with this label and
    # tolerates the control-plane taint. Without it the controller stays Pending.
    kubeadmConfigPatches:
      - |
        kind: InitConfiguration
        nodeRegistration:
          kubeletExtraArgs:
            node-labels: "ingress-ready=true"
    extraPortMappings:
      - containerPort: 80
        hostPort: 8080
        protocol: TCP
```

```bash
kind create cluster --config kind-config.yaml --wait 120s
kubectl config current-context     # kind-urlshortener
```

## 2. Build the images and side-load them

There is no registry. Images are pushed straight into the node's containerd.

```bash
docker compose -f docker/docker-compose.yml build backend frontend

# The chart composes {registry}/{repository}-{component}:{tag}, so retag to
# match what values-kind.yaml expects.
docker tag urlshortener-backend:local  local/urlshortener-backend:local
docker tag urlshortener-frontend:local local/urlshortener-frontend:local

kind load docker-image local/urlshortener-backend:local \
                      local/urlshortener-frontend:local --name urlshortener
```

> **`imagePullPolicy: IfNotPresent` is load-bearing.** There is no registry
> called `local`. With `Always`, every pod fails with ImagePullBackOff.

## 3. Ingress controller

```bash
kubectl apply -f https://raw.githubusercontent.com/kubernetes/ingress-nginx/controller-v1.15.1/deploy/static/provider/kind/deploy.yaml
kubectl wait -n ingress-nginx --for=condition=ready pod \
  --selector=app.kubernetes.io/component=controller --timeout=180s
```

## 4. Install the chart — in two steps, and here is why

```bash
helm install urlshortener k8s/helm/urlshortener \
  --namespace urlshortener --create-namespace \
  --values k8s/helm/urlshortener/values-kind.yaml \
  --set migrations.enabled=false \
  --wait --timeout 8m
```

**Migrations are disabled for the first install, deliberately.** The migration
Job is a `pre-install` hook, and a `pre-install` hook runs *before* the chart's
regular manifests — including the PostgreSQL StatefulSet it needs to connect
to. On a fresh install with an in-cluster database the hook has nothing to
migrate against and the release fails.

In AWS this never arises: RDS already exists before Helm runs. It is the same
class of problem that made the ConfigMap and Secret into `hook-weight: -10`
hooks for the EKS deployment.

So run the migration as an *upgrade*, where the database is already up:

```bash
ADMIN_KEY=$(openssl rand -base64 48 | tr -d '\n/+=' | head -c 48)
SALT=$(openssl rand -base64 32 | tr -d '\n/+=' | head -c 32)

helm upgrade urlshortener k8s/helm/urlshortener -n urlshortener \
  --values k8s/helm/urlshortener/values-kind.yaml \
  --set migrations.enabled=true \
  --set secrets.data.adminApiKey="$ADMIN_KEY" \
  --set secrets.data.ipHashSalt="$SALT" \
  --wait --timeout 8m

echo "$ADMIN_KEY"     # you will want this for the analytics endpoint
```

Verify the hook's *effect*, because a successful hook Job deletes itself:

```bash
kubectl -n urlshortener exec urlshortener-postgresql-0 -- \
  psql -U urlshortener -d urlshortener -c '\dt'
# alembic_version | click_events | links
```

## 5. Use it

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8080/health
ADMIN_API_KEY="$ADMIN_KEY" ./scripts/smoke-test.sh http://localhost:8080
```

Expect **24 passed**. The cloud run reports 25 — the extra check is "HSTS is
enabled", which Cloudflare adds. There is no Cloudflare here.

## 6. Optional: make the HPAs work

```bash
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml

# kind's kubelet serving certificates are self-signed for the node IP, so the
# scraper must be told to skip verification -- otherwise metrics-server never
# becomes ready and every HPA reads <unknown> forever.
kubectl -n kube-system patch deployment metrics-server --type=json \
  -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
kubectl -n kube-system rollout status deployment/metrics-server

helm upgrade urlshortener k8s/helm/urlshortener -n urlshortener \
  --values k8s/helm/urlshortener/values-kind.yaml \
  --reuse-values \
  --set backend.autoscaling.enabled=true --set worker.autoscaling.enabled=true
```

Then read the real numbers — **not** from `kubectl get hpa`, whose TARGETS
column contains spaces and is easy to mangle with `awk`:

```bash
kubectl -n urlshortener get hpa -o json \
  | jq -r '.items[] | .metadata.name as $n
           | (.status.currentMetrics // [])[]
           | "\($n): \(.resource.name) = \(.resource.current.averageUtilization)%"'
```

`<unknown>` immediately after creation is normal — the first scrape has not
landed. `<unknown>` that never resolves means metrics-server is broken or
absent, which is precisely the failure that left every HPA on the EKS cluster
inert while looking perfectly healthy.

## Kubernetes experiments

```bash
# self-healing
kubectl -n urlshortener delete pod -l app.kubernetes.io/component=backend
kubectl -n urlshortener get pods -w

# release history and rollback -- the real thing, safely
helm -n urlshortener history urlshortener
helm -n urlshortener rollback urlshortener 1 --wait
helm -n urlshortener history urlshortener

# what is actually deployed vs what the chart defaults to
helm -n urlshortener get values urlshortener          # overrides only
helm -n urlshortener get values urlshortener --all    # the full merge

# scale by hand (disable the HPA first, or it will fight you)
kubectl -n urlshortener scale deploy/urlshortener-backend --replicas=2
```

Break something on purpose and watch `--atomic` save you:

```bash
helm upgrade urlshortener k8s/helm/urlshortener -n urlshortener \
  --values k8s/helm/urlshortener/values-kind.yaml --reuse-values \
  --set global.imageTag=does-not-exist \
  --atomic --wait --timeout 2m
# the new pods never become ready, Helm rolls the release back automatically,
# and the running application is never affected
kubectl -n urlshortener get pods
```

## Tear it down

```bash
kind delete cluster --name urlshortener
```

Everything goes: cluster, volumes, images in the node. Nothing to audit and
nothing billing.

---

## What local cannot teach you

Be clear-eyed about the boundary. None of the following has a local equivalent
worth simulating:

| Not reproducible | Why it matters |
|---|---|
| OIDC federation to AWS | the whole keyless-deployment story |
| IRSA | pod-level AWS identity |
| Private-subnet data tier | "unreachable from the internet" is a routing property |
| NLB + Cloudflare | TLS termination, proxy hops, Flexible SSL traps |
| ECR immutable tags | what makes "roll back to the previous tag" meaningful |
| Spot reclaims | whether the PodDisruptionBudgets are real |
| HPA under genuine load | a laptop has no headroom to scale into |

For those, see [learning-runbook.md](learning-runbook.md) and deploy for real —
the whole environment costs about $0.50/hour and tears down in one command.

## Differences from the cloud deployment, in one table

| | Compose | kind | EKS |
|---|---|---|---|
| PostgreSQL | container | StatefulSet | RDS, private subnets |
| Redis | container | StatefulSet | ElastiCache |
| Ingress | nginx container | ingress-nginx + hostPort | ingress-nginx + NLB |
| TLS | none | none | Cloudflare (Flexible) |
| Proxy hops | 0 | 1 | 2 |
| Images | local daemon | side-loaded | ECR, immutable tags |
| Secrets | `.env` | chart-generated | Secrets Manager |
| Metrics collected | **yes** | no | no |
| Traces collected | **yes** | no | no |

## Troubleshooting

| Symptom | Cause |
|---|---|
| `ImagePullBackOff` on kind | images not side-loaded, or `imagePullPolicy: Always` |
| ingress-nginx pod `Pending` | the `ingress-ready=true` node label is missing |
| `connection refused` on :8080 | `extraPortMappings` missing, or Compose is holding the port |
| HPA stuck at `<unknown>` | metrics-server absent, or missing `--kubelet-insecure-tls` |
| Helm install hangs on a fresh cluster | the migration hook is running before PostgreSQL exists — see step 4 |
| 422 from `POST /api/links` | the field is `long_url`; unknown fields are rejected, not ignored |
| Everything is slow | Docker has too little memory; 4 GB is the practical floor |

---

*If a command here does not do what this document says, the document is wrong.*
