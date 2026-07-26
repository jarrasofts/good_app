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

## Install these first

Get these in place before starting; the rest of the document assumes them.

### Both modes

| Tool | Check | Windows | macOS |
|------|-------|---------|-------|
| **Docker** | `docker version` | Docker Desktop | Docker Desktop |
| **make** | `make --version` | `winget install ezwinports.make` | preinstalled |
| **Python** | `python --version` | `winget install Python.Python.3.12` | preinstalled |

Give Docker at least **4 GB** of memory — Settings → Resources on Docker
Desktop. Below that the stack starts and then dies in ways that look like
application bugs.

### Mode B only

| Tool | Check | Windows | macOS |
|------|-------|---------|-------|
| **kubectl** | `kubectl version --client` | `winget install Kubernetes.kubectl` | `brew install kubectl` |
| **helm** | `helm version` | `winget install Helm.Helm` | `brew install helm` |
| **kind** | `kind version` | `winget install Kubernetes.kind` | `brew install kind` |

### Optional

`k6` for the real load test — `make load-test` runs it in Docker if it is not
installed, so you do not need it. `jq` makes structured logs readable.

> **On Windows, a freshly installed tool will not appear in a terminal that was
> already open.** PATH changes do not propagate into running processes. Close
> the terminal and open a new one before concluding an install failed.

---

# A. Docker Compose

## Start it

```bash
cp .env.example .env
make up-obs          # app + Postgres + Redis + OTel + Jaeger + Prometheus + Grafana
make ps
```

`make up` starts only the application. `up-obs` adds the observability stack.
**Flower sits behind a third profile** and neither target starts it, so for the
full tour below run everything:

```bash
docker compose --profile observability --profile tools up --build -d
```

`make help` lists every target.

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
| http://localhost:5555 | **Flower** | Celery queue — admin/admin, needs `--profile tools` |

Verify the whole path in one command — the same script the deployment pipeline
ran against AWS:

```bash
make smoke
```

> If `make smoke` fails at "link creation returned 429", you have simply used up
> the write budget: the limiter allows 20 writes per 60-second window, and
> `make traffic` or a burst of experiments will exhaust it. Wait a minute. The
> rate limiter working is not the rate limiter broken.

## First five minutes — just use it

Before any internals. Open **http://localhost:8080**, paste a long URL, and
shorten it. Click the result. Then open
**http://localhost:8080/analytics** and enter the key
`local-dev-admin-key-change-me` — your click is there.

That is the entire product. Everything below explains how it holds together.

The same thing from a terminal, which is worth doing once because the rest of
this document builds on it:

```bash
SHORT=$(curl -s -X POST localhost:8000/api/links \
  -H 'content-type: application/json' \
  -d '{"long_url":"https://example.com/hello"}' \
  | python -c "import json,sys;print(json.load(sys.stdin)['short_code'])")

echo "created: http://localhost:8080/$SHORT"
curl -s -o /dev/null -w "redirect: %{http_code} -> %{redirect_url}\n" "localhost:8080/$SHORT"
```

> The field is `long_url`, not `target_url`. Unknown fields are **rejected**
> rather than ignored, so a typo returns 422 and tells you exactly which field
> it did not recognise. Try it.

Poke at the API interactively at **http://localhost:8000/docs** — every
endpoint, every schema, with a working "Try it out" button.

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

---

## See what just happened

This is the part that does not exist in the cloud deployment, and the main
reason to run locally at all. Make some traffic first, or every panel is
honestly empty:

```bash
make traffic         # ~30s of redirects, misses, writes and queries
```

That is a traffic *generator*, not a load test — it depends on nothing but
curl, and its job is to move the needles. The real load test is
[scripts/load-test.js](../scripts/load-test.js), which ramps to 400 virtual
users over five minutes and judges the result against the SLOs:

```bash
make load-test        # runs k6 in Docker if k6 is not installed
```

Pointing a 400-VU ramp at a laptop mostly measures the laptop, so save it for
when you are testing a change to the hot path rather than filling a dashboard.

### Grafana — is it healthy?

http://localhost:3000 (admin/admin). The dashboard and the Prometheus
datasource are both provisioned from
[monitoring/](../monitoring/), so there is nothing to click through on first
run. Start here: request rate, error rate, latency, cache behaviour, queue
depth — the four questions you actually ask about a running service.

### Jaeger — where did the time go?

http://localhost:16686. Choose service `urlshortener-api`, find a
`POST /api/links` trace, and expand it. The PostgreSQL and Redis calls appear
as child spans with their own timings, so "the API is slow" becomes "the
database call took 40ms of the 45ms" in about ten seconds.

### Flower — what is the queue doing?

http://localhost:5555, if you started the `tools` profile. It asks for
credentials — **admin / admin**, set by `FLOWER_AUTH` in `.env`. Basic auth is
on even locally because Flower can revoke and re-run tasks; an unauthenticated
port that does that is not something to leave lying around.

Click a short link, then watch the task arrive, run and complete. Clicks are
recorded asynchronously, and this is the clearest view of that you will get
anywhere.

### Prometheus — ask it yourself

http://localhost:9090. Two queries worth knowing before any others:

```promql
# request rate by endpoint
sum by (handler) (rate(http_requests_total[1m]))

# p95 latency
histogram_quantile(0.95, sum by (le, handler) (rate(http_request_duration_seconds_bucket[5m])))
```

Then look at **Status → Rules** for the alerts loaded from
[monitoring/alerting-rules.yml](../monitoring/alerting-rules.yml) — 13 of them,
in 4 groups. Read that file properly at some point: each alert documents *why it
fires* and *what to do about it*, which most alert definitions leave out.

> **Status → Targets will show `postgres` and `redis` as DOWN, and that is
> expected.** [monitoring/prometheus.yml](../monitoring/prometheus.yml) scrapes
> `postgres-exporter:9187` and `redis-exporter:9121`, and neither exporter is
> part of the Compose stack — the config anticipates them, nothing runs them.
> `urlshortener-api` and `prometheus` are the two targets that matter and both
> should be UP. Nothing you did caused this.

### Follow one request through everything

```bash
ID="learn-$(date +%s)"
curl -s -o /dev/null -H "X-Request-ID: $ID" localhost:8080/api/links \
  -H 'content-type: application/json' -d '{"long_url":"https://example.com/trace"}'
docker compose logs --no-log-prefix backend celery_worker | grep "$ID"
```

One identifier, two services. That is the whole point of the correlation-ID
middleware, and it is the first thing you reach for in an incident.

---

## Going deeper

Four experiments, in the order the questions tend to occur to you. Each one
demonstrates a decision recorded in [ADR.md](ADR.md), and each takes a couple
of minutes.

### 1. Why was the redirect so fast? — the async click pipeline

The redirect returns *before* the click is recorded ([ADR-003](ADR.md)).
Recording it inline would put a database write on the hot path of the one
operation that has to be instant.

```bash
curl -s -o /dev/null -w "redirect returned in %{time_total}s\n" "localhost:8080/$SHORT"
docker compose logs celery_worker --tail 20 | grep -i click
```

The log line lands *after* the redirect already returned. Flower shows the same
thing as a task moving through the queue.

### 2. Why is the second hit faster? — cache-aside

The redirect path reads Redis first and falls back to PostgreSQL
([ADR-002](ADR.md)).

```bash
for i in 1 2 3; do
  curl -s -o /dev/null -w "  %{http_code} in %{time_total}s\n" "localhost:8080/$SHORT"
done

docker compose exec redis redis-cli --scan --pattern 'link:*'
```

The hit ratio, which is the number that decides whether the cache is earning
its keep:

```promql
rate(urlshortener_cache_operations_total{result="hit"}[5m])
  / rate(urlshortener_cache_operations_total[5m])
```

### 3. What stops someone scanning for valid codes? — negative caching

Unknown codes are cached too ([ADR-010](ADR.md)), so a scan is absorbed by
Redis instead of becoming one database query per guess.

```bash
for i in $(seq 1 20); do curl -s -o /dev/null "localhost:8080/nope$i"; done
for i in $(seq 1 20); do curl -s -o /dev/null "localhost:8080/nope$i"; done  # again

# A miss is stored under the SAME `link:` prefix as a hit, with a sentinel
# value -- not in a separate keyspace. Worth knowing before you go hunting for
# a `missing:*` pattern that does not exist.
docker compose exec redis redis-cli --scan --pattern 'link:nope*' | head -3
docker compose exec redis redis-cli get "link:nope1" | cat -v   # ^@__miss__
```

A negative hit is its own label value rather than being counted as a hit:

```promql
rate(urlshortener_cache_operations_total{result="negative"}[5m])
```

### 4. What happens when Redis dies? — rate limiting that fails open

The limiter is a sliding window in Redis, and it **fails open** on purpose
([ADR-008](ADR.md)): if the cache dies, the service keeps serving rather than
returning 429 to everyone.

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

Failing open is the right trade here, but it must never be silent — so it has
its own metric, and that metric has its own alert:

```promql
rate(urlshortener_rate_limit_decisions_total{decision="failed_open"}[5m])
```

---

# B. kind + Helm

A real Kubernetes cluster in a container. Same chart, same templates, same
probes, same migration hook as EKS — everything AWS provided is replaced by
in-cluster StatefulSets.

Everything from [Install these first](#install-these-first) applies, plus
`kubectl`, `helm` and `kind` from the Mode B table there.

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

> **The ingress here is host-based, and that bites anything in a container.**
> The rule matches `Host: localhost`, so a request arriving with any other Host
> header gets a 404 from ingress-nginx rather than reaching the application.
> From your shell this is invisible, because curl sets `Host: localhost`
> automatically. From a container it is not: reaching the host as
> `host.docker.internal:8080` returns **404**, and the identical request with
> `Host: localhost` returns **200**. Worth knowing before concluding the
> deployment is broken.
>
> ```bash
> docker run --rm curlimages/curl -s -o /dev/null -w '%{http_code}\n' \
>   --add-host host.docker.internal:host-gateway \
>   -H 'Host: localhost' http://host.docker.internal:8080/health
> ```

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
