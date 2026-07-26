#!/usr/bin/env bash
# =============================================================================
# Build, load and deploy the chart onto the local kind cluster.
#
#   ./scripts/kind-deploy.sh          (or: make kind-deploy)
#
# Assumes the cluster exists -- `make kind-up` creates it.
#
# THE TWO-PHASE INSTALL IS NOT A QUIRK OF THIS SCRIPT
# ---------------------------------------------------
# The migration Job is a `pre-install` hook, and Helm runs pre-install hooks
# BEFORE the chart's ordinary manifests. With an in-cluster database that means
# the migration runs before the PostgreSQL StatefulSet it needs to connect to
# exists, and the release fails.
#
# In AWS the question never arises: RDS is there long before Helm runs. Locally
# the fix is to install once with migrations disabled and then immediately
# upgrade with them enabled, at which point the database is up and the
# `pre-upgrade` hook has something to talk to.
#
# Re-running this is safe. It reuses the existing admin key rather than
# generating a new one, so the credential you were handed the first time keeps
# working.
# =============================================================================

set -euo pipefail

readonly NAMESPACE="${NAMESPACE:-urlshortener}"
readonly RELEASE="${RELEASE:-urlshortener}"
readonly CLUSTER="${KIND_CLUSTER:-urlshortener}"
readonly CHART="k8s/helm/urlshortener"
readonly VALUES="${VALUES:-${CHART}/values-kind.yaml}"

readonly GREEN=$'\033[0;32m' BOLD=$'\033[1m' RESET=$'\033[0m'
step() { printf '\n%s==>%s %s\n' "$BOLD" "$RESET" "$*"; }
ok() { printf '  %sOK%s  %s\n' "$GREEN" "$RESET" "$*"; }
die() {
    printf '\n  %s\n\n' "$*" >&2
    exit 1
}

command -v kind >/dev/null || die "kind is not installed. See docs/local-runbook.md."
kind get clusters 2>/dev/null | grep -qx "$CLUSTER" || die "No kind cluster named '${CLUSTER}'. Run: make kind-up"

kubectl config use-context "kind-${CLUSTER}" >/dev/null 2>&1 || true

# -----------------------------------------------------------------------------
step "Building images"
# -----------------------------------------------------------------------------
docker compose -f docker/docker-compose.yml build backend frontend
ok "built"

# -----------------------------------------------------------------------------
step "Side-loading into the node"
# -----------------------------------------------------------------------------
# There is no registry. The chart composes {registry}/{repository}-{component},
# so the images are retagged to match what values-kind.yaml expects and pushed
# straight into the node's containerd. imagePullPolicy is IfNotPresent for the
# same reason: nothing named `local` resolves as a registry.
docker tag urlshortener-backend:local local/urlshortener-backend:local
docker tag urlshortener-frontend:local local/urlshortener-frontend:local
kind load docker-image \
    local/urlshortener-backend:local \
    local/urlshortener-frontend:local \
    --name "$CLUSTER"
ok "loaded"

# -----------------------------------------------------------------------------
step "Deploying"
# -----------------------------------------------------------------------------
if helm status "$RELEASE" -n "$NAMESPACE" >/dev/null 2>&1; then
    # Reuse the key that already exists, so re-running does not silently rotate
    # the credential printed at the end of the last run.
    admin_key="$(kubectl -n "$NAMESPACE" get secret "${RELEASE}-secrets" \
        -o jsonpath='{.data.ADMIN_API_KEY}' 2>/dev/null | base64 -d 2>/dev/null || true)"
    salt="$(kubectl -n "$NAMESPACE" get secret "${RELEASE}-secrets" \
        -o jsonpath='{.data.IP_HASH_SALT}' 2>/dev/null | base64 -d 2>/dev/null || true)"
    ok "existing release found — reusing its credentials"
else
    admin_key=""
    salt=""

    # Phase one. Migrations off, because the pre-install hook would otherwise
    # run before PostgreSQL exists. See the header.
    helm install "$RELEASE" "$CHART" \
        --namespace "$NAMESPACE" --create-namespace \
        --values "$VALUES" \
        --set migrations.enabled=false \
        --wait --timeout 8m
    ok "installed (migrations deferred)"
fi

[[ -n "$admin_key" ]] || admin_key="$(openssl rand -base64 48 | tr -d '\n/+=' | head -c 48)"
[[ -n "$salt" ]] || salt="$(openssl rand -base64 32 | tr -d '\n/+=' | head -c 32)"

# Phase two: the database is up, so the pre-upgrade hook can migrate it.
helm upgrade "$RELEASE" "$CHART" \
    --namespace "$NAMESPACE" \
    --values "$VALUES" \
    --set migrations.enabled=true \
    --set secrets.data.adminApiKey="$admin_key" \
    --set secrets.data.ipHashSalt="$salt" \
    --wait --timeout 8m
ok "deployed and migrated"

# -----------------------------------------------------------------------------
step "Ready"
# -----------------------------------------------------------------------------
kubectl -n "$NAMESPACE" get pods

cat <<EOF

  App .............. http://localhost:8080
  Analytics ........ http://localhost:8080/analytics
  Admin API key .... ${admin_key}

  Verify:   ADMIN_API_KEY='${admin_key}' ./scripts/smoke-test.sh http://localhost:8080
  Traffic:  ./scripts/generate-traffic.sh http://localhost:8080 30
  Teardown: make kind-down

EOF
