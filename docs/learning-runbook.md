# Learning runbook

A guided tour of everything this repository actually stands up, written so you
can explore it yourself rather than take anyone's word for it. Every command
here is real and runs against the real system.

**This is not the incident runbook.** If something is broken right now, go to
[runbook.md](runbook.md). If you want to know *why* a decision was made, go to
[ADR.md](ADR.md). This document answers a third question: *what is here, how do
I look at it, and what happens if I poke it?*

The single most useful habit while reading: **run the command before you read
the explanation.** The explanation will make more sense, and occasionally the
system will disagree with the document — at which point the system is right and
the document needs a pull request.

> **On the console instructions.** Most sections end with an *In the console*
> table, because clicking through a thing you have just queried is a fast way to
> build a mental map, and because a screenshot is sometimes the only artefact
> someone else will accept. Two caveats, stated once:
>
> - **The CLI output is authoritative.** Consoles cache, scope to a region, and
>   are redesigned without warning. When they disagree, believe the API.
> - **These paths are the only part of this document not executed end to end**,
>   because the environment they describe is created and destroyed on demand.
>   Navigation labels drift; the resource names never do.
>
> Region matters more than anything else in the console: everything here is in
> **eu-west-1 (Ireland)**, and a console set to another region shows an
> empty account with no warning that it is lying to you.

---

## Contents

| # | Area | You will be able to |
|---|------|---------------------|
| 0 | [Access](#0-access-15-minutes) | Reach AWS, the cluster and GitHub |
| 1 | [The shape of it](#1-the-shape-of-it) | Explain the whole system in one breath |
| 2 | [AWS](#2-aws) | Navigate the account and prove the network claims |
| 3 | [Kubernetes](#3-kubernetes) | Read workloads, scaling, probes and ingress |
| 4 | [Helm](#4-helm) | Understand what is deployed and roll it back |
| 5 | [Images and ECR](#5-images-and-ecr) | Trace a running pod back to a commit |
| 6 | [CI/CD](#6-cicd) | Ship a change and watch it deploy |
| 7 | [Observability](#7-observability) | Use Grafana, Prometheus, traces and alerts |
| 8 | [Cloudflare](#8-cloudflare) | Explain how a request reaches a pod |
| 9 | [The code](#9-the-code) | Find the hot path and the interesting parts |
| 10 | [Cost and lifecycle](#10-cost-and-lifecycle) | Know what money is being spent and stop it |
| 11 | [How do I find out…](#11-how-do-i-find-out) | Answer questions without asking anyone |
| 12 | [Deliberately missing](#12-deliberately-missing) | Know the gaps before someone else finds them |

### Three routes through this

- **One hour — "what did I just deploy?"** → sections 1, 3, 4, 8, then 10.
- **Half a day — "I want to be able to operate this"** → add 2, 5, 6, 11.
- **Deep — "I want to be able to rebuild it"** → all of it, then read
  [ADR.md](ADR.md) end to end and rebuild from scratch with
  `scripts/aws/deploy.sh`.

---

## 0. Access (15 minutes)

You need four tools. Everything else is optional.

```bash
aws --version        # AWS CLI v2
kubectl version --client
helm version
gh --version         # GitHub CLI
```

### AWS

The deploy identity is a named profile. Confirm you are who you think you are —
this is the command to run whenever anything behaves strangely:

```bash
export AWS_PROFILE=deploy
export AWS_REGION=eu-west-1
aws sts get-caller-identity
```

### The cluster

`update-kubeconfig` writes a context into `~/.kube/config`. It does not grant
you any Kubernetes permission — that comes from an EKS *access entry*, which is
a separate thing and a common source of confusion (see §2).

```bash
aws eks update-kubeconfig --region eu-west-1 --name urlshortener-development
kubectl config current-context
kubectl get nodes
```

If `kubectl get nodes` says `Unauthorized`, you are authenticated and not
authorised — your IAM principal has no access entry. That distinction is worth
internalising now; it costs people hours.

### Naming

Nearly everything is `urlshortener-development`, because Terraform composes
`${project_name}-${environment}`. Where names differ, they are noted.

| Thing | Name |
|-------|------|
| EKS cluster | `urlshortener-development` |
| Kubernetes namespace | `urlshortener` |
| Helm release | `urlshortener` |
| ECR repositories | `urlshortener-backend`, `urlshortener-frontend` |
| Public URL | `https://short.jarrasoft.co.uk` |

---

## 1. The shape of it

```
    browser
       │  https
       ▼
  ┌─────────────┐   Cloudflare proxy ("orange cloud"), Flexible SSL:
  │ Cloudflare  │   terminates TLS, speaks plain HTTP to the origin
  └─────────────┘
       │  http
       ▼
  ┌─────────────┐   AWS Network Load Balancer, created by the
  │     NLB     │   ingress-nginx Service of type LoadBalancer
  └─────────────┘
       │
       ▼
  ┌─────────────────────────────────────────────────────────┐
  │ EKS cluster  urlshortener-development                   │
  │                                                         │
  │  ingress-nginx  ──path──►  frontend (nginx, static SPA) │
  │        │                                                │
  │        └── /api, /health ──►  backend (FastAPI)         │
  │                                   │                     │
  │                                   ├──► RDS PostgreSQL   │
  │                                   ├──► ElastiCache Redis│
  │                                   └──► Redis queue      │
  │                                            │            │
  │                              worker (Celery) ◄──────────┘
  └─────────────────────────────────────────────────────────┘
```

Three ideas explain most of the design:

1. **The redirect path is the hot path.** It is cached in Redis, including
   *negative* results, so a flood of unknown codes never reaches PostgreSQL
   ([ADR-002](ADR.md), [ADR-010](ADR.md)).
2. **Click recording is asynchronous.** The redirect returns immediately and a
   Celery worker writes the click afterwards ([ADR-003](ADR.md)). You can watch
   this happen in §3.
3. **The data tier has no route to the internet.** RDS lives in subnets with no
   NAT route at all. §2 has the experiment that proves it.

---

## 2. AWS

### What exists

```bash
cd terraform
terraform output          # the whole inventory, with a summary block at the end
```

| Resource | What it is here | Why it matters |
|----------|-----------------|----------------|
| VPC `10.90.0.0/16` | 2 AZs, three subnet tiers | public / private / database |
| NAT gateway | **one**, shared | ~$0.045/hr, the second-largest line item |
| EKS | `urlshortener-development` | control plane ~$0.10/hr, fixed |
| Nodes | 3 × t3.small **spot** | cheap; a reclaim exercises the PDBs |
| RDS | `db.t4g.micro` PostgreSQL 16 | single-AZ, in database subnets |
| ElastiCache | `cache.t4g.micro` Redis | cache **and** Celery broker |
| ECR | two repositories | immutable tags |
| Secrets Manager | one JSON secret | app credentials + admin API key |
| IAM OIDC | GitHub Actions federation | no long-lived keys |

### See it yourself

```bash
# Networking: notice the database subnets have no NAT route
aws ec2 describe-subnets --filters "Name=vpc-id,Values=$(terraform output -raw vpc_id)" \
  --query 'Subnets[].{Name:Tags[?Key==`Name`]|[0].Value,CIDR:CidrBlock,AZ:AvailabilityZone}' \
  --output table

# The cluster
aws eks describe-cluster --name urlshortener-development \
  --query 'cluster.{version:version,endpoint:endpoint,public:resourcesVpcConfig.endpointPublicAccess}'

# Managed addons — metrics-server is here for a reason, see §3
aws eks list-addons --cluster-name urlshortener-development --output table
```

### In the console

| To see | Go to | Look for |
|--------|-------|----------|
| The VPC and its three subnet tiers | **VPC → Your VPCs**, then **Subnets**, filtered by that VPC | nine subnets: public, private, database |
| **That the database tier has no way out** | **VPC → Route tables** → the database subnets' table → *Routes* | only a `local` route. No `0.0.0.0/0`, no NAT — this is the console version of the experiment below |
| The cluster | **EKS → Clusters → urlshortener-development** | *Overview* for version and endpoint |
| Node group and instances | same cluster → **Compute** | one managed node group, 3 × t3.small, capacity type SPOT |
| Add-ons | same cluster → **Add-ons** | coredns, kube-proxy, vpc-cni, **metrics-server** |
| Who may reach the cluster | same cluster → **Access** | the access entries, including the GitHub deploy role |
| The database | **RDS → Databases → urlshortener-development** → *Connectivity & security* | **Publicly accessible: No**, and a DB subnet group of database subnets |
| The cache | **ElastiCache → Redis caches** | one `cache.t4g.micro` node |
| The secret | **Secrets Manager → urlshortener-development/app-…** | *Retrieve secret value* shows the JSON keys |
| The GitHub trust | **IAM → Roles → urlshortener-development-gha-deploy** → *Trust relationships* | the `sub` condition pinning repo and environment |
| The identity provider | **IAM → Identity providers** | `token.actions.githubusercontent.com` |

The route table is the one worth clicking. "Private" is not a checkbox anywhere
— it is the *absence* of a default route, and seeing that absence in a table you
would expect to be busy makes the design click faster than any diagram.

### Experiment — prove the database is private

This is the most valuable five minutes in this document.

```bash
# From your laptop. Expect a timeout or connection refused, NOT a banner.
RDS=$(cd terraform && terraform output -raw database_endpoint | cut -d: -f1)
nc -vz -w 5 "$RDS" 5432 ; echo "exit=$?"

# From inside the cluster. Expect success.
kubectl -n urlshortener run netcheck --rm -it --restart=Never \
  --image=busybox:1.36 -- nc -vz -w 5 "$RDS" 5432
```

Same hostname, two different answers. That is a routing property of the VPC, not
a firewall rule you could accidentally delete in the console.

### IAM: authentication vs authorisation

The GitHub deploy role is worth reading in full — it is the clearest example in
the repository of least privilege and of the auth/authz split.

```bash
aws iam get-role --role-name urlshortener-development-gha-deploy \
  --query 'Role.AssumeRolePolicyDocument'

# Being allowed to call the EKS API is NOT the same as being allowed to do
# anything with it. This is the second half:
aws eks list-associated-access-policies \
  --cluster-name urlshortener-development \
  --principal-arn "$(terraform output -raw github_deploy_role_arn)"
```

Read [terraform/github-oidc.tf](../terraform/github-oidc.tf) alongside it. The
comments explain why the trust policy pins numeric repository IDs — a detail
that is invisible until it fails, and cost real time to diagnose.

---

## 3. Kubernetes

### What is running

```bash
kubectl -n urlshortener get all
kubectl -n urlshortener get pods -o wide      # which node each pod is on
kubectl -n urlshortener describe deploy urlshortener-backend | head -40
```

Three deployments: `backend` (FastAPI), `worker` (Celery, same image with a
different command) and `frontend` (nginx serving the built SPA).

### Configuration and secrets

```bash
kubectl -n urlshortener get cm -o yaml | grep -E "BASE_URL|ENVIRONMENT|TRUSTED_PROXY|HSTS|RATE_LIMIT" | head
kubectl -n urlshortener get secret urlshortener-secrets -o jsonpath='{.data}' | tr ',' '\n' | cut -d'"' -f2
```

Note that the second command prints **key names only**. The values are
base64-encoded, not encrypted; anyone who can read the Secret can read them.
That is a property of Kubernetes Secrets generally and a thing to know rather
than to be surprised by.

### Scaling

```bash
kubectl -n urlshortener get hpa
```

You should see real numbers (`cpu: 3%/75%`), not `<unknown>`. If you see
`<unknown>`, **metrics-server is missing and every HPA in the cluster is
decorative** — the objects exist, the UI looks healthy, and nothing ever
scales. That happened here; it is why `metrics-server` is an explicit EKS addon
in [terraform/main.tf](../terraform/main.tf).

The worker's CPU request is 250m and that number is measured, not guessed: a
Celery prefork pool with concurrency 4 costs ~136m *while completely idle*.
HPA utilisation is a percentage **of the request**, so a 50m request would read
as 272% at idle and scale to maximum on an empty queue.

### In the console

EKS shows live Kubernetes objects without kubectl: **EKS → Clusters →
urlshortener-development → Resources**.

| To see | Go to |
|--------|-------|
| The three Deployments and their replica counts | *Resources → Workloads → Deployments* |
| Pods, with node placement and restart counts | *Resources → Workloads → Pods* |
| The HPAs and their current targets | *Resources → Cluster → Horizontal Pod Autoscalers* |
| The ConfigMap | *Resources → Config and secrets → ConfigMaps* |
| The Ingress and its rules | *Resources → Service and networking → Ingresses* |
| The load balancer the Ingress created | **EC2 → Load balancers** — an NLB, not in the EKS console at all |

> **"Your current IAM principal doesn't have access to Kubernetes objects on
> this cluster" is the expected message if you have not been granted access.**
> It is the same authentication-versus-authorisation split as §2, surfacing in a
> different place: you can see the cluster *exists* because that is an AWS API
> call, and you cannot see inside it because that is a Kubernetes API call. The
> fix is an access entry, not an IAM policy.

Note what is **not** in the console: `helm history`, `helm get values`, the
release revisions. Helm state lives in Secrets inside the namespace, and no AWS
screen renders it. §4 is CLI-only for that reason.

### Experiment — watch a self-healing rollout

```bash
kubectl -n urlshortener get pods -w &          # leave this running
kubectl -n urlshortener delete pod -l app.kubernetes.io/component=backend --wait=false
# watch the ReplicaSet replace them; the site stays up because of the PDB and
# because two replicas are spread across nodes
curl -s -o /dev/null -w "%{http_code}\n" https://short.jarrasoft.co.uk/health
kill %1
```

### Experiment — see the asynchronous click pipeline

```bash
# 1. create a link (needs the admin key only for analytics, not for creation)
SHORT=$(curl -s -X POST https://short.jarrasoft.co.uk/api/links \
  -H 'content-type: application/json' \
  -d '{"long_url":"https://example.com/learning"}' | python -c "import json,sys;print(json.load(sys.stdin)['short_code'])")
echo "created $SHORT"
# the field is long_url, not target_url — the API rejects unknown fields
# outright rather than ignoring them, so a typo fails loudly with a 422

# 2. follow the redirect and time it — this should be fast, ~100-400ms
curl -s -o /dev/null -w "redirect %{http_code} in %{time_total}s\n" \
  "https://short.jarrasoft.co.uk/$SHORT"

# 3. watch the worker pick the click up AFTER the redirect already returned
kubectl -n urlshortener logs -l app.kubernetes.io/component=worker --tail=20 | grep -i click
```

### The migration Job

Database migrations run as a Helm hook before each upgrade, not as an init
container and not by hand.

```bash
kubectl -n urlshortener get jobs
```

You will often see **no Job at all**, and that is success rather than failure: a
hook Job that completes is deleted. So do not check for the Job — check for its
*effect*, which is that the tables exist:

```bash
bash scripts/aws/verify-deployment.sh https://short.jarrasoft.co.uk | grep -i migration
# PASS  migrations applied -- links, click_events and alembic_version all exist
```

An early version of that script looked for the Job itself and warned on every
healthy deployment. Verifying the effect rather than the mechanism is the
general lesson.

---

## 4. Helm

Helm is the unit of deployment. Everything in the `urlshortener` namespace was
produced by one release.

```bash
helm -n urlshortener list
helm -n urlshortener history urlshortener        # every deploy, with revisions
helm -n urlshortener get values urlshortener     # only what was OVERRIDDEN
helm -n urlshortener get values urlshortener --all | head -40   # the full merge
```

`get values` without `--all` is the more useful of the two: it shows the delta
from the chart defaults, which is usually what you actually want to know.

### Where the values come from

There are three layers, and knowing which is which saves a lot of confusion:

| Layer | File | Contains |
|-------|------|----------|
| Defaults | [values.yaml](../k8s/helm/urlshortener/values.yaml) | in-cluster Postgres/Redis, dev-sized |
| Environment | [values-staging.yaml](../k8s/helm/urlshortener/values-staging.yaml) | the real shape of this deployment |
| Injected | `--set` in the pipeline | account-specific endpoints |

The endpoints are injected rather than committed because they change every time
the stack is rebuilt. **A counter-intuitive detail**: with
`secrets.create=false`, `postgresql.external.host` does *not* wire up the
application — the pods read `DATABASE_URL` from the pre-existing Secret. The
values only satisfy a `required` guard in the templates.

### Render without deploying

The safest way to understand a chart is to render it and read the YAML:

```bash
helm template urlshortener k8s/helm/urlshortener \
  --values k8s/helm/urlshortener/values-staging.yaml \
  --set global.imageRegistry=example.com --set global.imageTag=test \
  --set postgresql.external.host=db.example.com \
  --set redis.external.host=cache.example.com > /tmp/rendered.yaml

grep -c '^kind:' /tmp/rendered.yaml
grep -E '^kind:' /tmp/rendered.yaml | sort | uniq -c
```

### Rolling back

```bash
helm -n urlshortener history urlshortener
helm -n urlshortener rollback urlshortener 0 --wait    # 0 = previous revision
```

**A rollback reverts the application, not the database.** If the deploy you are
undoing ran a migration, the schema is still migrated. This is the single most
important limitation of the rollback story here.

---

## 5. Images and ECR

### Trace a running pod back to a commit

This is the exercise that makes the supply chain click.

```bash
# 1. what is actually running?
kubectl -n urlshortener get deploy urlshortener-backend \
  -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
# -> <account>.dkr.ecr.eu-west-1.amazonaws.com/urlshortener-backend:sha-<commit>

# 2. the tag IS the commit
git log --oneline -1 <commit>

# 3. and the image in ECR
aws ecr describe-images --repository-name urlshortener-backend \
  --image-ids imageTag=sha-<commit> \
  --query 'imageDetails[0].{pushed:imagePushedAt,digest:imageDigest,size:imageSizeInBytes}'
```

### Why tags are immutable

```bash
aws ecr describe-repositories --repository-names urlshortener-backend \
  --query 'repositories[0].imageTagMutability'      # IMMUTABLE
```

Pushing over an existing tag is rejected by the registry. That is what makes
"roll back to the previous tag" a meaningful instruction: a tag cannot come to
mean something new after you deployed it. It is also why the pipeline checks
whether a tag already exists before promoting — re-running a deploy is normal
and must not fail.

### In the console

**ECR → Repositories → urlshortener-backend → Images.**

| To see | Look for |
|--------|----------|
| What has been promoted | one row per tag, each `sha-<commit>` — paste a tag into `git log` and you have the commit |
| That tags cannot be reused | repository → *Edit* → **Tag immutability: Immutable** |
| Vulnerability findings | the *Scan status* column, populated because scan-on-push is enabled |
| Which image is actually deployed | compare the digest here with the digest on the running pod (`kubectl get pod -o jsonpath='{..imageID}'`) |

Comparing **digests** rather than tags is the habit worth forming. A tag is a
label someone chose; the digest is what is running. Here they cannot drift apart
because the registry rejects a re-push — but that guarantee is exactly what most
registries do not give you by default.

### Promotion, not rebuilding

CI builds once and pushes to ghcr.io. The deploy **copies the manifest** into
ECR rather than rebuilding:

```bash
grep -A12 "Promote the CI-built images" .github/workflows/deploy.yml
```

Rebuilding for each environment would mean deploying something that was never
tested. The nodes also cannot pull from ghcr.io at all — it is private and they
hold no credentials — whereas the node role already has ECR read access.

---

## 6. CI/CD

### The four workflows

| Workflow | Trigger | Does |
|----------|---------|------|
| CI · Backend | push, PR | ruff, mypy, pytest + testcontainers, audit, image build |
| CI · Frontend | push, PR | eslint, prettier, tsc, vitest, **bundle budget**, image |
| Terraform | push, PR on `terraform/**` | fmt, validate, tflint, checkov, plan |
| Deploy | after CI on main, or manual | promote → deploy → smoke test → rollback |

```bash
gh run list --limit 10
gh run view --log <run-id>
```

### Ship a change end to end

`main` is protected: required checks, admins included, no direct pushes.

```bash
git checkout -b my-change
# ...edit...
git commit -am "docs: my change"
git push -u origin my-change
gh pr create --fill
gh pr checks --watch          # the required checks must pass
gh pr merge --squash
```

Then watch it deploy itself:

```bash
gh run watch $(gh run list --workflow=Deploy --limit 1 --json databaseId --jq '.[0].databaseId')
```

### Deploy or roll back by hand

```bash
gh workflow run Deploy -f action=deploy   -f environment=staging
gh workflow run Deploy -f action=rollback -f environment=staging
```

### In the GitHub UI

| To see | Go to |
|--------|-------|
| Every run, and why one was skipped | **Actions** → pick a workflow in the left sidebar |
| What a deploy actually did | a Deploy run → the **Summary** page — the job writes image tag, commit, URL and previous revision there deliberately, so this is readable without opening logs |
| Which commit is live in an environment | **Actions → Environments → staging**, or the *Deployments* entry on the repository home page |
| The environment's secrets and variables | **Settings → Environments → staging** — names and last-updated only; values are write-only, including for you |
| That CI is enforcing rather than advisory | **Settings → Branches** (or **Rules → Rulesets**) → the rule on `main` |
| Why a pull request is blocked | the PR's **Checks** tab, and the merge box listing which required checks have not reported |

The Summary page is the one to know. `$GITHUB_STEP_SUMMARY` is where the deploy
job records what it did, so the answer to "what shipped, and when" is one click
rather than a log search.

> A **skipped** Deploy run is a normal outcome, not a failure. Open it and the
> `Check for cluster configuration` job will say the deploy secrets are absent —
> which is exactly what you should see when no environment is provisioned.

### How the pipeline authenticates

No AWS keys are stored in GitHub. The job requests a short-lived OIDC token and
AWS exchanges it for temporary credentials. The `Show the OIDC subject claim`
step prints the token's subject on every run — that is deliberate, because when
this breaks the error message from AWS names no cause whatsoever.

---

## 7. Observability

**Read this first, because it is the most common misunderstanding here:
Grafana, Prometheus, Jaeger and the OpenTelemetry collector are NOT running in
the cloud environment.** The cluster has `metrics-server` (for HPA) and nothing
else. The application exposes metrics and is instrumented for tracing; there is
simply nothing deployed to collect them.

The full observability stack runs **locally**, and that is where you should
learn it.

### The local stack

```bash
make up-obs      # compose: app + postgres + redis + otel + jaeger + prometheus + grafana + flower
```

| Tool | URL | Login | Use it for |
|------|-----|-------|-----------|
| Grafana | http://localhost:3000 | admin/admin | dashboards |
| Prometheus | http://localhost:9090 | — | raw queries, alert rules |
| Jaeger | http://localhost:16686 | — | distributed traces |
| Flower | http://localhost:5555 | — | Celery queue and workers |
| App | http://localhost:8080 | — | generate traffic |

Generate some load, then look at it:

```bash
for i in $(seq 1 50); do
  curl -s -X POST localhost:8000/api/links -H 'content-type: application/json' \
    -d '{"long_url":"https://example.com/'$i'"}' > /dev/null
done
```

### The metrics that matter

Try these in Prometheus (http://localhost:9090/graph):

```promql
# cache effectiveness — the whole point of ADR-002
rate(urlshortener_cache_operations_total{result="hit"}[5m])
  / rate(urlshortener_cache_operations_total[5m])

# is the rate limiter failing open? (it does that on purpose when Redis dies)
rate(urlshortener_rate_limit_decisions_total{decision="failed_open"}[5m])

# clicks that never made it to the queue
rate(urlshortener_click_events_dispatched_total{status="failed"}[5m])

# short code collisions — should be nearly zero
rate(urlshortener_short_code_collisions_total[30m])
```

Every one of these has a corresponding alert in
[monitoring/alerting-rules.yml](../monitoring/alerting-rules.yml). Read that
file — the alerts are documented with *why they fire* and *what to do*, which is
the part most alert definitions omit.

```bash
grep -E "alert:|summary:|runbook" monitoring/alerting-rules.yml | head -30
```

### Traces

In Jaeger, find a trace for `POST /api/links` and expand it. You will see the
database call and the Redis call as child spans. Then follow the same request
across services using its correlation ID (§9).

### Metrics from the cloud pods

Even without Prometheus deployed, the endpoint is live:

```bash
kubectl -n urlshortener get svc
kubectl -n urlshortener port-forward svc/urlshortener-backend 8000:8000 &
curl -s localhost:8000/metrics | grep urlshortener_ | head -20
kill %1
```

**Careful:** these counters are **per pod**, and the ingress load-balances. If
you scrape one replica you are seeing one replica's view — which is exactly the
bug that made an early version of the verification script report "cache hits
0 → 0" while the cache was working perfectly.

### What it would take to have this in the cloud

Install `kube-prometheus-stack`, then flip two switches that are already wired
into the chart:

```yaml
monitoring:
  serviceMonitor: { enabled: true }
  prometheusRule: { enabled: true }
```

They are off because the CRDs do not exist on this cluster, and a ServiceMonitor
without its CRD fails the Helm apply outright with `no matches for kind`.

---

## 8. Cloudflare

### The request path

`browser → Cloudflare (TLS terminated) → NLB → ingress-nginx → pod`

```bash
# Cloudflare is in front — look at the headers it adds
curl -sI https://short.jarrasoft.co.uk/ | grep -iE "server|cf-|strict-transport"

# The record itself
bash scripts/aws/cloudflare-dns.sh get short.jarrasoft.co.uk
```

### In the Cloudflare dashboard

Select the zone (`jarrasoft.co.uk`), then:

| To see | Go to | Look for |
|--------|-------|----------|
| The record pointing at AWS | **DNS → Records** | a `CNAME` for `short` whose target is the NLB hostname |
| **That the proxy is on** | same row | the cloud icon is **orange**, not grey. Grey means DNS-only: traffic bypasses Cloudflare entirely and hits the NLB directly over plain HTTP |
| Why the origin never sees HTTPS | **SSL/TLS → Overview** | encryption mode **Flexible** — this single setting is why `hstsEnabled` is false and why ssl-redirect must stay off |
| Whether traffic is actually being proxied | **Analytics & Logs → Traffic** | requests appear here only for proxied records |

The orange cloud is the highest-leverage toggle in the whole system. Off, and
you lose TLS termination, the CDN, and one of the two `X-Forwarded-For` hops the
application is configured to expect — so `trustedProxyHops: 2` becomes wrong and
rate limiting starts keying on the wrong address.

### Two traps worth understanding

**1. Trusted proxy hops.** The app counts `X-Forwarded-For` entries from the
**right**. There are two proxies (Cloudflare, then ingress-nginx), so
`trustedProxyHops: 2`. Under-count and a client can spoof its IP and escape rate
limiting entirely; over-count and you rate-limit Cloudflare itself.

**2. Flexible SSL and HSTS.** Cloudflare terminates TLS and speaks **plain
HTTP** to the origin. Two consequences:

- `hstsEnabled: false` deliberately. An HSTS header would pin browsers to https
  for this domain; if the orange cloud were ever switched off, the site becomes
  unreachable until the pin expires, with no way to recall it.
- Never enable `ssl-redirect` on the ingress. The origin sees http, would
  redirect to https, and Cloudflare would follow it into an infinite loop.

Prove the proxy is really in the path:

```bash
dig +short short.jarrasoft.co.uk        # Cloudflare IPs, not the NLB
```

---

## 9. The code

Read in this order. It is about 90 minutes and covers the parts that matter.

| Order | File | Why |
|-------|------|-----|
| 1 | [backend/app/main.py](../backend/app/main.py) | the app factory; middleware order is load-bearing |
| 2 | [backend/app/api/endpoints/redirect.py](../backend/app/api/endpoints/redirect.py) | the hot path, cache-aside, negative caching |
| 3 | [backend/app/core/config.py](../backend/app/core/config.py) | 12-factor settings; refuses to boot an unsafe production config |
| 4 | [backend/app/core/security.py](../backend/app/core/security.py) | SSRF guard, alias sanitising, client IP derivation |
| 5 | [backend/app/services/](../backend/app/services/) | short-code allocation: optimistic insert, no read-then-write race |
| 6 | [backend/app/tasks/](../backend/app/tasks/) | the Celery side of the click pipeline |
| 7 | [frontend/src/](../frontend/src/) | React, small and conventional |

### Two details that repay attention

**Middleware order.** In `main.py`, `_register_metrics` must run *before*
`_register_routers`, or the `/{short_code}` catch-all route swallows `/metrics`.
The comment there says so; the ordering is not stylistic.

**`GET` and `HEAD`.** The redirect uses `@router.api_route(methods=["GET",
"HEAD"])` rather than `@router.get`. FastAPI's `APIRoute` — unlike Starlette's
plain `Route` — does not add HEAD automatically, and every link validator,
crawler, uptime monitor and chat-app unfurler probes with HEAD. Without it they
all report every short link as broken.

### Follow one request everywhere

```bash
ID="learn-$(date +%s)"
curl -s -o /dev/null -H "X-Request-ID: $ID" https://short.jarrasoft.co.uk/health
kubectl -n urlshortener logs -l app.kubernetes.io/component=backend --tail=200 \
  | grep "$ID"
```

Logs are structured JSON — pipe them through `jq` for anything non-trivial.

### Running the tests

```bash
make backend-test     # pytest, real Postgres and Redis via testcontainers
make frontend-test    # vitest
make check            # everything CI runs
```

The backend tests start real containers rather than mocking the database
([ADR-009](ADR.md)). They are slower and they catch things mocks cannot.

---

## 10. Cost and lifecycle

```
EKS control plane  $0.10/hr   fixed, the largest single item
NAT gateway        $0.045/hr  cannot be removed: private nodes need egress
NLB                ~$0.025/hr
RDS t4g.micro      ~$0.016/hr
ElastiCache micro  ~$0.016/hr
nodes (3 × spot)   ~$0.015/hr
                   ─────────
                   ~$0.50/hr   ≈ $12/day
```

This profile is designed to be **destroyed**, not left running. The saving comes
entirely from the hours it does not exist.

### In the console

| To see | Go to |
|--------|-------|
| What today is costing | **Billing and Cost Management → Cost Explorer**, group by *Service* |
| Yesterday's actual bill | **Billing → Bills**, expand by service |
| Whether the teardown really worked | **Billing → Cost Explorer** the following day: a nonzero figure means something survived |
| A quick sweep for survivors | **Resource Groups → Tag Editor**, region eu-west-1, all resource types, tag `Name = urlshortener-development` |

Two console habits worth having after any teardown, because both bill quietly
and neither is obvious from a resource list: **EC2 → Elastic IPs** (charged when
*not* attached to anything) and **EC2 → Volumes** (charged whether attached or
not). `teardown.sh` audits both, but the console is where you look when you want
to be certain rather than told.

Cost Explorer data lags by up to 24 hours, so "the graph still shows spend" the
hour after a teardown is expected and not evidence of a leak.

```bash
# stop everything
APP_HOSTNAME=short.jarrasoft.co.uk ./scripts/aws/teardown.sh eu-west-1

# build it again (~25 minutes, fully scripted)
./scripts/aws/deploy.sh eu-west-1
```

**After a rebuild, CD needs rewiring.** The RDS endpoint, Redis endpoint and
secret ARN all change, and the pipeline reads them from GitHub Environment
variables that are currently set by hand:

```bash
gh variable list --env staging
```

---

## 11. How do I find out…

| Question | Command |
|----------|---------|
| Is it up? | `curl -sI https://short.jarrasoft.co.uk/health` |
| What version is live? | `kubectl -n urlshortener get deploy -o jsonpath='{.items[*].spec.template.spec.containers[0].image}'` |
| What changed, and when? | `helm -n urlshortener history urlshortener` |
| Who deployed it? | `gh run list --workflow=Deploy --limit 5` |
| Why is a pod unhealthy? | `kubectl -n urlshortener describe pod <name>` |
| What is in the logs? | `kubectl -n urlshortener logs -l app.kubernetes.io/component=backend --tail=100 \| jq .` |
| Is the queue backed up? | `kubectl -n urlshortener logs -l app.kubernetes.io/component=worker --tail=50` |
| Is everything actually correct? | `bash scripts/aws/verify-deployment.sh https://short.jarrasoft.co.uk` |
| What does it cost right now? | AWS Cost Explorer, or the table in §10 |
| Why was it built this way? | [ADR.md](ADR.md) |
| It is broken at 3am | [runbook.md](runbook.md) |
| I want to click, not type | the *In the console* table in the section you are reading |
| Can I learn this without deploying? | yes — [local-runbook.md](local-runbook.md) |

`verify-deployment.sh` is the best single command in the repository: it checks
20 architectural claims against the live system, including that RDS is
unreachable from outside and reachable from inside.

---

## 12. Deliberately missing

Knowing the gaps is part of knowing the system. None of these are accidents.

| Gap | Consequence | Where |
|-----|-------------|-------|
| No Prometheus/Grafana in the cloud | metrics are exposed, nothing collects them | §7 |
| NetworkPolicies not enforced | the vpc-cni addon rejects `ENABLE_NETWORK_POLICY`; creating unenforced policies would be worse, so they are off | `values-staging.yaml` |
| `values-production.yaml` is fiction | still contains `sho.rt`, a fake RDS host and account `123456789012`; a production deploy would fail | §4 |
| Only one environment | staging → production promotion is unexercised | §6 |
| Rollback does not revert migrations | schema changes survive a rollback | §4 |
| No drift detection | nothing notices when the cluster stops matching the repo | — |
| Cluster-admin deploy role | broader than needed; should be namespace-scoped | `github-oidc.tf` |
| Single NAT, 2 AZs, single-AZ RDS | not highly available; fine for an ephemeral verification stack, wrong for production | `ephemeral.tfvars` |

### Six things that were genuinely surprising

Worth reading even if you skip everything else — each cost real time and none
would have been caught by a lint, a plan, a template render or a test suite.

1. **Every HPA was inert.** EKS does not install metrics-server. The HPAs
   existed, reported `<unknown>` forever, and never scaled. Nothing warned.
2. **`ENABLE_PREFIX_DELEGATION` did nothing.** kubelet's `--max-pods` is fixed at
   node bootstrap, so nodes stayed at 8 pods and scheduling failed with "Too
   many pods" while CPU sat at 26%.
3. **HEAD returned 405 on every short link.** FastAPI does not add HEAD to a GET
   route. Every uptime monitor would have reported the whole service down.
4. **nginx `add_header` does not inherit** if the current level defines any
   header of its own — so security headers silently vanished on static paths.
5. **The OIDC subject is not what the docs show.** It carries numeric repository
   IDs, and AWS's error names no cause.
6. **Path-filtered CI is incompatible with deploy-by-commit-SHA.** A
   backend-only commit never built a frontend image, making that SHA
   undeployable.

---

*Corrections belong in a pull request. If a command here does not do what the
document says, the document is wrong.*
