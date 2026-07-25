#!/usr/bin/env bash
# =============================================================================
# Deploy the full stack to AWS, end to end.
#
#   ./scripts/aws/deploy.sh [region]
#
# Sequence:
#   1. Terraform  -- VPC, EKS, RDS, ElastiCache, ECR, generated secrets
#   2. Images     -- build linux/amd64, push to ECR
#   3. Cluster    -- kubeconfig, ingress-nginx (creates the NLB)
#   4. Secrets    -- Secrets Manager -> Kubernetes Secret
#   5. App        -- helm install, pointed at RDS/ElastiCache and the NLB name
#   6. Report     -- print the public URL
#
# ALWAYS pair this with scripts/aws/teardown.sh. At roughly $0.45/hour this is
# cheap for a few hours and expensive for a month.
#
# Idempotent: safe to re-run after a failure at any step.
# =============================================================================

set -euo pipefail

AWS="${AWS_CLI:-aws}"
REGION="${1:-${AWS_REGION:-eu-west-1}}"
TF_DIR="${TF_DIR:-terraform}"
TFVARS="${TFVARS:-environments/ephemeral.tfvars}"
NAMESPACE="${NAMESPACE:-urlshortener}"
CHART="${CHART:-k8s/helm/urlshortener}"

if [[ -t 1 ]]; then
    GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; RED=$'\033[0;31m'; BLUE=$'\033[0;34m'; RESET=$'\033[0m'
else
    GREEN=""; YELLOW=""; RED=""; BLUE=""; RESET=""
fi
step() { printf '\n%s================ %s ================%s\n' "$BLUE" "$1" "$RESET"; }
ok()   { printf '%s  OK%s    %s\n' "$GREEN" "$RESET" "$1"; }
warn() { printf '%s  WARN%s  %s\n' "$YELLOW" "$RESET" "$1"; }
info() { printf '        %s\n' "$1"; }
die()  { printf '%s  FAIL%s  %s\n' "$RED" "$RESET" "$1" >&2; exit 1; }

for tool in terraform kubectl helm docker; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is required but not on PATH"
done
command -v "$AWS" >/dev/null 2>&1 || die "AWS CLI not found (set AWS_CLI)"

ACCOUNT_ID="$("$AWS" sts get-caller-identity --query Account --output text)" \
    || die "no valid AWS credentials -- run 'aws configure' or 'aws login'"

# -----------------------------------------------------------------------------
# Bridge the AWS CLI's credentials to Terraform.
#
# `aws login` and `aws sso login` store credentials in a CLI-specific cache that
# the AWS SDK for Go -- which Terraform uses -- cannot read. Terraform then falls
# through its whole provider chain and ends at the EC2 instance metadata
# service, failing with a baffling
#
#     no EC2 IMDS role found ... 169.254.169.254 ... unreachable network
#
# even though `aws sts get-caller-identity` works perfectly. Exporting them as
# environment variables is the supported bridge. Harmless when credentials are
# already static: it re-exports the same values.
# -----------------------------------------------------------------------------
if "$AWS" configure export-credentials --format env >/dev/null 2>&1; then
    eval "$("$AWS" configure export-credentials --format env)"
    ok "credentials exported for Terraform"

    # Temporary credentials expire. A deploy takes ~25 minutes and an EKS apply
    # is a single uninterruptible operation, so expiry mid-flight leaves a
    # half-built stack that is still billing. Fail BEFORE spending anything.
    if [[ -n "${AWS_CREDENTIAL_EXPIRATION:-}" ]]; then
        REMAINING_MIN="$(python -c "
import datetime, sys
exp = datetime.datetime.fromisoformat('${AWS_CREDENTIAL_EXPIRATION}'.replace('Z', '+00:00'))
now = datetime.datetime.now(datetime.timezone.utc)
print(int((exp - now).total_seconds() // 60))" 2>/dev/null || echo 999)"

        if (( REMAINING_MIN < 40 )); then
            die "credentials expire in ${REMAINING_MIN} minutes; a deploy needs ~25 and must not be interrupted.
        Refresh them first (aws login / aws sso login), or use an IAM user
        access key, which does not expire."
        fi
        info "credentials valid for another ${REMAINING_MIN} minutes"
    fi
fi
ECR_REGISTRY="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com"
IMAGE_TAG="$(git rev-parse --short=12 HEAD 2>/dev/null || date +%s)"

info "Account:  ${ACCOUNT_ID}"
info "Region:   ${REGION}"
info "Registry: ${ECR_REGISTRY}"
info "Tag:      ${IMAGE_TAG}"

# =============================================================================
step "1/6  Terraform"
# =============================================================================
BUCKET="urlshortener-tfstate-${ACCOUNT_ID}-${REGION}"

terraform -chdir="$TF_DIR" init -no-color -reconfigure \
    -backend-config="bucket=${BUCKET}" \
    -backend-config="key=ephemeral/terraform.tfstate" \
    -backend-config="region=${REGION}" >/dev/null
ok "terraform initialised (state in s3://${BUCKET})"

terraform -chdir="$TF_DIR" apply -auto-approve -no-color -var-file="$TFVARS"
ok "infrastructure applied"

tf() { terraform -chdir="$TF_DIR" output -raw "$1"; }
CLUSTER_NAME="$(tf cluster_name)"
DB_HOST="$(tf database_endpoint)"
DB_NAME="$(tf database_name)"
REDIS_HOST="$(tf redis_endpoint)"
APP_SECRET_ARN="$(tf app_secret_arn)"

info "cluster: ${CLUSTER_NAME}"
info "rds:     ${DB_HOST}"
info "redis:   ${REDIS_HOST}"

# =============================================================================
step "2/6  Build and push images (linux/amd64)"
# =============================================================================
# The nodes are x86_64. Building on an ARM machine without --platform produces
# images that schedule fine and then CrashLoopBackOff with "exec format error".
"$AWS" ecr get-login-password --region "$REGION" \
    | docker login --username AWS --password-stdin "$ECR_REGISTRY" >/dev/null
ok "authenticated to ECR"

docker build --platform linux/amd64 \
    -t "${ECR_REGISTRY}/urlshortener-backend:${IMAGE_TAG}" \
    -f backend/Dockerfile --target runtime backend
docker push "${ECR_REGISTRY}/urlshortener-backend:${IMAGE_TAG}" >/dev/null
ok "backend image pushed"

docker build --platform linux/amd64 \
    -t "${ECR_REGISTRY}/urlshortener-frontend:${IMAGE_TAG}" \
    -f frontend/Dockerfile --target runtime .
docker push "${ECR_REGISTRY}/urlshortener-frontend:${IMAGE_TAG}" >/dev/null
ok "frontend image pushed"

# =============================================================================
step "3/6  Cluster access and ingress controller"
# =============================================================================
"$AWS" eks update-kubeconfig --name "$CLUSTER_NAME" --region "$REGION" >/dev/null
kubectl cluster-info >/dev/null || die "cannot reach the cluster API"
ok "kubeconfig configured"

kubectl get nodes -o wide
kubectl wait --for=condition=Ready nodes --all --timeout=10m
ok "all nodes ready"

helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx >/dev/null 2>&1 || true
helm repo update >/dev/null

# The chart's ingress uses `ingressClassName: nginx`, so a controller providing
# that class must exist. This is what creates the public NLB -- and therefore
# what teardown.sh must remove BEFORE terraform destroy.
helm upgrade --install ingress-nginx ingress-nginx/ingress-nginx \
    --namespace ingress-nginx --create-namespace \
    --set controller.service.type=LoadBalancer \
    --set controller.service.annotations."service\.beta\.kubernetes\.io/aws-load-balancer-type"=nlb \
    --set controller.replicaCount=1 \
    --set controller.resources.requests.cpu=50m \
    --set controller.resources.requests.memory=90Mi \
    --wait --timeout 10m
ok "ingress-nginx installed"

info "waiting for the load balancer hostname..."
LB_HOST=""
for _ in $(seq 1 60); do
    LB_HOST="$(kubectl get svc ingress-nginx-controller -n ingress-nginx \
        -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null || true)"
    [[ -n "$LB_HOST" ]] && break
    sleep 10
done
[[ -n "$LB_HOST" ]] || die "load balancer did not get a hostname"
ok "load balancer: ${LB_HOST}"

# -----------------------------------------------------------------------------
# Optional: point a real domain at the load balancer.
#
# This has to happen HERE, not earlier: the NLB hostname does not exist until
# ingress-nginx has created it. That is precisely why the DNS record cannot just
# be committed to a values file the way the domain itself can.
#
# The three derived settings below are not cosmetic. Each one silently
# misbehaves if the domain is added without it:
#
#   PUBLIC_URL -> config.baseUrl
#       What POST /api/links echoes back. Left as the LB hostname, every short
#       link you hand out points at an ELB address instead of your domain.
#
#   INGRESS_HOST -> ingress.hosts[0].host
#       The ingress rule matches on Host. A request for short.example.com
#       matches no rule and 404s before reaching any pod.
#
#   PROXY_HOPS -> config.trustedProxyHops
#       With Cloudflare the chain is `<client>, <cf-edge>`. At 1 hop the app
#       reads the CLOUDFLARE address as the client, so every visitor shares a
#       single rate-limit bucket and throttles everyone else. 2 is correct for
#       Cloudflare + ingress-nginx.
# -----------------------------------------------------------------------------
INGRESS_HOST="$LB_HOST"
PUBLIC_URL="http://${LB_HOST}"
PROXY_HOPS=1

if [[ -n "${APP_HOSTNAME:-}" ]]; then
    # `set +e` around the call: exit code 2 means "not configured", which is a
    # skip rather than a failure, and `set -e` would abort the deploy on it.
    set +e
    ./scripts/aws/cloudflare-dns.sh upsert "$APP_HOSTNAME" "$LB_HOST"
    DNS_STATUS=$?
    set -e

    case "$DNS_STATUS" in
        0)
            INGRESS_HOST="$APP_HOSTNAME"
            if [[ "${CLOUDFLARE_PROXIED:-true}" == "true" ]]; then
                # Cloudflare terminates TLS, so the public URL is https even
                # though the origin only ever serves http.
                PUBLIC_URL="https://${APP_HOSTNAME}"
                PROXY_HOPS=2
            else
                PUBLIC_URL="http://${APP_HOSTNAME}"
                PROXY_HOPS=1
            fi
            ok "public URL: ${PUBLIC_URL}"
            ;;
        2)
            warn "APP_HOSTNAME is set but CLOUDFLARE_API_TOKEN is not -- using the LB hostname"
            ;;
        *)
            die "DNS update failed; refusing to deploy behind a hostname that does not resolve"
            ;;
    esac
else
    info "APP_HOSTNAME not set -- using the load balancer hostname over plain HTTP"
fi

# =============================================================================
step "4/6  Secrets: AWS Secrets Manager -> Kubernetes"
# =============================================================================
# In a long-lived environment this is External Secrets Operator's job. For a
# short verification run, reading once and creating the Secret directly is
# equivalent and far less machinery. The values are piped, never printed.
SECRET_JSON="$("$AWS" secretsmanager get-secret-value \
    --secret-id "$APP_SECRET_ARN" --region "$REGION" \
    --query SecretString --output text)"

read_secret() { printf '%s' "$SECRET_JSON" | python -c "import json,sys;print(json.load(sys.stdin)['$1'])"; }

kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f - >/dev/null

# ElastiCache has in-transit encryption on, so the URLs are rediss://. kombu and
# redis-py both require ssl_cert_reqs to be stated explicitly for a TLS Redis
# URL; without it the worker fails at startup with an opaque SSL error.
REDIS_URL="$(read_secret REDIS_URL)?ssl_cert_reqs=required"
BROKER_URL="$(read_secret CELERY_BROKER_URL)?ssl_cert_reqs=required"
RESULT_URL="$(read_secret CELERY_RESULT_BACKEND)?ssl_cert_reqs=required"

kubectl create secret generic urlshortener-secrets \
    --namespace "$NAMESPACE" \
    --from-literal=DATABASE_URL="$(read_secret DATABASE_URL)" \
    --from-literal=REDIS_URL="$REDIS_URL" \
    --from-literal=CELERY_BROKER_URL="$BROKER_URL" \
    --from-literal=CELERY_RESULT_BACKEND="$RESULT_URL" \
    --from-literal=ADMIN_API_KEY="$(read_secret ADMIN_API_KEY)" \
    --from-literal=IP_HASH_SALT="$(read_secret IP_HASH_SALT)" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
ok "Kubernetes Secret created (6 keys, no values echoed)"

# =============================================================================
step "5/6  Deploy the application"
# =============================================================================
helm upgrade --install urlshortener "$CHART" \
    --namespace "$NAMESPACE" \
    --set global.imageRegistry="$ECR_REGISTRY" \
    --set global.imageRepository="urlshortener" \
    --set global.imageTag="$IMAGE_TAG" \
    --set environment=development \
    --set config.baseUrl="${PUBLIC_URL}" \
    --set config.corsOrigins="${PUBLIC_URL}" \
    --set config.trustedProxyHops="${PROXY_HOPS}" \
    `# HSTS stays off even behind Cloudflare TLS. If the orange cloud is ever` \
    `# switched off afterwards, a browser holding the HSTS pin refuses to fall` \
    `# back to http and the site is unreachable until the pin expires.` \
    --set config.hstsEnabled=false \
    --set secrets.create=false \
    --set secrets.existingSecret=urlshortener-secrets \
    --set postgresql.enabled=false \
    --set postgresql.external.host="$DB_HOST" \
    --set postgresql.external.database="$DB_NAME" \
    --set redis.enabled=false \
    --set redis.external.host="$REDIS_HOST" \
    --set ingress.hosts[0].host="$INGRESS_HOST" \
    --set ingress.hosts[0].paths[0].path=/api \
    --set ingress.hosts[0].paths[0].pathType=Prefix \
    --set ingress.hosts[0].paths[0].service=backend \
    --set ingress.hosts[0].paths[1].path=/health \
    --set ingress.hosts[0].paths[1].pathType=Prefix \
    --set ingress.hosts[0].paths[1].service=backend \
    --set ingress.hosts[0].paths[2].path=/ \
    --set ingress.hosts[0].paths[2].pathType=Prefix \
    --set ingress.hosts[0].paths[2].service=frontend \
    --set backend.replicaCount=2 \
    --set backend.autoscaling.minReplicas=2 \
    --set worker.replicaCount=1 \
    --set worker.autoscaling.minReplicas=1 \
    --set frontend.replicaCount=1 \
    --set frontend.autoscaling.enabled=false \
    --atomic --wait --timeout 12m
ok "application deployed"

kubectl get pods -n "$NAMESPACE" -o wide

# =============================================================================
step "6/6  Ready"
# =============================================================================
printf '\n%sPublic URL:%s  %s\n' "$GREEN" "$RESET" "$PUBLIC_URL"
printf '%sDashboard:%s   %s/analytics\n' "$GREEN" "$RESET" "$PUBLIC_URL"
if [[ "$INGRESS_HOST" != "$LB_HOST" ]]; then
    printf '%sOrigin:%s      %s  (Cloudflare proxies to this)\n' "$GREEN" "$RESET" "$LB_HOST"
fi
echo
info "Verify:  ADMIN_API_KEY=\$(aws secretsmanager get-secret-value --secret-id ${APP_SECRET_ARN} --region ${REGION} --query SecretString --output text | python -c \"import json,sys;print(json.load(sys.stdin)['ADMIN_API_KEY'])\") ./scripts/smoke-test.sh ${PUBLIC_URL}"
echo
printf '%sREMEMBER:%s this costs ~$0.45/hour. Tear it down with:\n' "$YELLOW" "$RESET"
if [[ -n "${APP_HOSTNAME:-}" ]]; then
    printf '  APP_HOSTNAME=%s ./scripts/aws/teardown.sh %s\n' "$APP_HOSTNAME" "$REGION"
    printf '  (passing APP_HOSTNAME is what removes the DNS record too)\n\n'
else
    printf '  ./scripts/aws/teardown.sh %s\n\n' "$REGION"
fi
