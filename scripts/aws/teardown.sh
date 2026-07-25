#!/usr/bin/env bash
# =============================================================================
# Tear the whole stack down, in the order that actually works.
#
#   ./scripts/aws/teardown.sh [region]
#
# READ THIS BEFORE CHANGING THE ORDER
# ------------------------------------
# `terraform destroy` on its own is NOT sufficient for an EKS stack, and the
# failure mode costs real money.
#
# Kubernetes creates AWS load balancers itself, in response to Service
# type=LoadBalancer and Ingress objects. Terraform has no idea they exist. When
# you destroy the stack, Terraform tries to delete the VPC, the VPC refuses
# because those load balancers still have ENIs in its subnets, and destroy fails
# roughly 20 minutes in -- leaving a half-deleted stack, an orphaned NLB and an
# orphaned VPC, both still billing. This is the single most common way an EKS
# teardown leaves money on the meter.
#
# So the order is:
#   0. delete the DNS record            (before its target stops existing)
#   1. helm uninstall the application   (removes its Services)
#   2. helm uninstall ingress-nginx     (removes the NLB)
#   3. delete any remaining LoadBalancer Services, as a safety net
#   4. WAIT for the load balancers and their ENIs to actually disappear
#   5. only then, terraform destroy
#   6. audit for anything left behind
#
# Step 4 is not optional. Load balancer deletion is asynchronous; Terraform will
# race it and lose.
#
# Pass APP_HOSTNAME (and CLOUDFLARE_API_TOKEN) to have step 0 do anything:
#   APP_HOSTNAME=short.example.com ./scripts/aws/teardown.sh eu-west-1
#
# The script is idempotent and safe to re-run after a partial failure.
# =============================================================================

set -uo pipefail  # deliberately NOT -e: teardown must continue past failures

AWS="${AWS_CLI:-aws}"
REGION="${1:-${AWS_REGION:-eu-west-1}}"
CLUSTER="${CLUSTER_NAME:-urlshortener-development}"
NAMESPACE="${NAMESPACE:-urlshortener}"
TF_DIR="${TF_DIR:-terraform}"

if [[ -t 1 ]]; then
    GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; RED=$'\033[0;31m'; BLUE=$'\033[0;34m'; RESET=$'\033[0m'
else
    GREEN=""; YELLOW=""; RED=""; BLUE=""; RESET=""
fi

step() { printf '\n%s== %s ==%s\n' "$BLUE" "$1" "$RESET"; }
ok()   { printf '%s  OK%s    %s\n' "$GREEN" "$RESET" "$1"; }
warn() { printf '%s  WARN%s  %s\n' "$YELLOW" "$RESET" "$1"; }
info() { printf '        %s\n' "$1"; }

# Bridge the CLI's credentials to Terraform. `aws login` / `aws sso login` keep
# them in a cache the AWS SDK for Go cannot read, so Terraform would otherwise
# fall through to EC2 instance metadata and fail with an unreachable-network
# error even though the CLI works fine. See the longer note in deploy.sh.
#
# Unlike deploy.sh this does NOT abort on a short expiry window: a teardown that
# runs out of credentials halfway is still far better than one that never
# started, and the script is idempotent -- refresh and re-run.
if "$AWS" configure export-credentials --format env >/dev/null 2>&1; then
    eval "$("$AWS" configure export-credentials --format env)"
    if [[ -n "${AWS_CREDENTIAL_EXPIRATION:-}" ]]; then
        REMAINING_MIN="$(python -c "
import datetime
exp = datetime.datetime.fromisoformat('${AWS_CREDENTIAL_EXPIRATION}'.replace('Z', '+00:00'))
now = datetime.datetime.now(datetime.timezone.utc)
print(int((exp - now).total_seconds() // 60))" 2>/dev/null || echo 999)"
        (( REMAINING_MIN < 25 )) && warn "credentials expire in ${REMAINING_MIN} min; refresh and re-run if teardown stalls"
    fi
fi

# -----------------------------------------------------------------------------
step "0/7  Remove the DNS record"
# -----------------------------------------------------------------------------
# First, deliberately. Once the load balancer is gone the record points at
# nothing, and a CNAME dangling at a deleted ELB hostname is worse than no
# record at all: AWS reuses those hostnames, so it can eventually resolve to
# somebody else's load balancer.
#
# Skipped silently when APP_HOSTNAME or CLOUDFLARE_API_TOKEN is unset.
if [[ -n "${APP_HOSTNAME:-}" ]]; then
    ./scripts/aws/cloudflare-dns.sh delete "$APP_HOSTNAME"
    case $? in
        0) : ;;
        2) info "CLOUDFLARE_API_TOKEN not set -- leaving DNS alone" ;;
        *) warn "could not delete the DNS record for ${APP_HOSTNAME}; remove it by hand" ;;
    esac
else
    info "APP_HOSTNAME not set -- no DNS record to remove"
fi

# -----------------------------------------------------------------------------
step "1/7  Remove the Kubernetes workloads"
# -----------------------------------------------------------------------------
if "$AWS" eks describe-cluster --name "$CLUSTER" --region "$REGION" >/dev/null 2>&1; then
    "$AWS" eks update-kubeconfig --name "$CLUSTER" --region "$REGION" >/dev/null 2>&1 \
        && ok "kubeconfig updated" || warn "could not update kubeconfig"

    if command -v helm >/dev/null 2>&1; then
        helm uninstall urlshortener -n "$NAMESPACE" --wait --timeout 5m 2>/dev/null \
            && ok "application release uninstalled" \
            || info "no application release found (already gone)"
    fi
else
    info "cluster not found -- already destroyed, skipping to Terraform"
fi

# -----------------------------------------------------------------------------
step "2/7  Remove the ingress controller (this is what owns the load balancer)"
# -----------------------------------------------------------------------------
if command -v helm >/dev/null 2>&1 && command -v kubectl >/dev/null 2>&1; then
    helm uninstall ingress-nginx -n ingress-nginx --wait --timeout 5m 2>/dev/null \
        && ok "ingress-nginx uninstalled" \
        || info "no ingress-nginx release found"
fi

# -----------------------------------------------------------------------------
step "3/7  Safety net: delete any remaining LoadBalancer Services"
# -----------------------------------------------------------------------------
# A Service the Helm releases did not own -- left by a failed install, or created
# by hand during debugging -- still holds an NLB and still blocks the VPC.
if command -v kubectl >/dev/null 2>&1 && kubectl cluster-info >/dev/null 2>&1; then
    LB_SERVICES="$(kubectl get svc --all-namespaces \
        -o jsonpath='{range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.namespace}/{.metadata.name}{"\n"}{end}' 2>/dev/null)"
    if [[ -n "$LB_SERVICES" ]]; then
        while IFS= read -r svc; do
            [[ -z "$svc" ]] && continue
            info "deleting Service $svc"
            kubectl delete svc "${svc#*/}" -n "${svc%%/*}" --timeout=3m 2>/dev/null
        done <<< "$LB_SERVICES"
        ok "LoadBalancer Services deleted"
    else
        ok "no LoadBalancer Services remain"
    fi
else
    info "cluster unreachable -- relying on the wait below"
fi

# -----------------------------------------------------------------------------
step "4/7  Wait for the load balancers to actually disappear"
# -----------------------------------------------------------------------------
# THE STEP PEOPLE SKIP. Deletion is asynchronous: the API returns immediately,
# but the ENIs linger for a minute or two, and Terraform will race them.
VPC_ID="$(cd "$TF_DIR" && terraform output -raw vpc_id 2>/dev/null || true)"

DEADLINE=$(( SECONDS + 420 ))
while (( SECONDS < DEADLINE )); do
    REMAINING=0
    for kind in v2 classic; do
        if [[ "$kind" == "v2" ]]; then
            COUNT="$("$AWS" elbv2 describe-load-balancers --region "$REGION" \
                --query "length(LoadBalancers[?VpcId=='${VPC_ID:-none}'])" --output text 2>/dev/null || echo 0)"
        else
            COUNT="$("$AWS" elb describe-load-balancers --region "$REGION" \
                --query "length(LoadBalancerDescriptions[?VPCId=='${VPC_ID:-none}'])" --output text 2>/dev/null || echo 0)"
        fi
        [[ "$COUNT" =~ ^[0-9]+$ ]] && REMAINING=$(( REMAINING + COUNT ))
    done

    if (( REMAINING == 0 )); then
        ok "no load balancers remain in the VPC"
        break
    fi
    info "${REMAINING} load balancer(s) still deleting... ($(( DEADLINE - SECONDS ))s left)"
    sleep 15
done
(( SECONDS >= DEADLINE )) && warn "timed out waiting; destroy may fail on VPC dependencies"

# -----------------------------------------------------------------------------
step "5/7  terraform destroy"
# -----------------------------------------------------------------------------
if [[ -d "$TF_DIR/.terraform" ]]; then
    (cd "$TF_DIR" && terraform destroy \
        -auto-approve \
        -no-color \
        -var-file=environments/ephemeral.tfvars) \
        && ok "terraform destroy completed" \
        || warn "terraform destroy reported errors -- see the audit below"
else
    warn "$TF_DIR/.terraform not found; run terraform init first"
fi

# -----------------------------------------------------------------------------
step "6/7  Audit: is anything still billable?"
# -----------------------------------------------------------------------------
# Trust but verify. A clean 'destroy' message is not the same as an empty
# account, and the difference shows up on next month's bill.
LEFTOVERS=0
check() {
    local label="$1" count="$2"
    if [[ "$count" =~ ^[0-9]+$ ]] && (( count > 0 )); then
        printf '%s  LEFT%s  %s: %s\n' "$RED" "$RESET" "$label" "$count"
        LEFTOVERS=$(( LEFTOVERS + count ))
    else
        ok "$label: none"
    fi
}

check "EKS clusters"      "$("$AWS" eks list-clusters --region "$REGION" --query 'length(clusters)' --output text 2>/dev/null)"
check "RDS instances"     "$("$AWS" rds describe-db-instances --region "$REGION" --query 'length(DBInstances)' --output text 2>/dev/null)"
check "RDS snapshots"     "$("$AWS" rds describe-db-snapshots --region "$REGION" --snapshot-type manual --query 'length(DBSnapshots)' --output text 2>/dev/null)"
check "ElastiCache groups" "$("$AWS" elasticache describe-replication-groups --region "$REGION" --query 'length(ReplicationGroups)' --output text 2>/dev/null)"
check "NAT gateways"      "$("$AWS" ec2 describe-nat-gateways --region "$REGION" --filter 'Name=state,Values=available,pending' --query 'length(NatGateways)' --output text 2>/dev/null)"
check "Load balancers"    "$("$AWS" elbv2 describe-load-balancers --region "$REGION" --query 'length(LoadBalancers)' --output text 2>/dev/null)"
check "EC2 instances"     "$("$AWS" ec2 describe-instances --region "$REGION" --filters 'Name=instance-state-name,Values=running,pending,stopping,stopped' --query 'length(Reservations[].Instances[])' --output text 2>/dev/null)"
check "Elastic IPs"       "$("$AWS" ec2 describe-addresses --region "$REGION" --query 'length(Addresses)' --output text 2>/dev/null)"
check "Unattached EBS"    "$("$AWS" ec2 describe-volumes --region "$REGION" --filters 'Name=status,Values=available' --query 'length(Volumes)' --output text 2>/dev/null)"

echo
if (( LEFTOVERS > 0 )); then
    printf '%sTeardown incomplete: %s billable resource(s) remain.%s\n' "$RED" "$LEFTOVERS" "$RESET"
    printf 'Re-run this script; if something persists, delete it in the console.\n'
    exit 1
fi

printf '%sTeardown complete. Nothing billable remains in %s.%s\n' "$GREEN" "$REGION" "$RESET"
printf 'The Terraform state bucket is intentionally kept (a few KB, free tier).\n'
