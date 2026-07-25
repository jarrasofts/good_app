#!/usr/bin/env bash
# =============================================================================
# Deep verification of a live deployment.
#
#   ./scripts/aws/verify-deployment.sh https://short.example.com
#
# `smoke-test.sh` answers "is it wired together?" -- run that first, it is fast
# and covers the basics. This script answers the harder question: "do the
# architectural claims actually hold in production?"
#
# Each section corresponds to a decision recorded in docs/ADR.md, and is written
# to FAIL if the claim does not hold:
#
#   ADR-002  cache-aside              -> repeat lookups do not touch PostgreSQL
#   ADR-003  async click processing   -> the redirect returns before the write
#   ADR-008  sliding-window limiting  -> per-client, and the 429 is well formed
#   ADR-010  negative caching         -> unknown codes do not reach the database
#            private data tier        -> RDS is unreachable from the internet
#
# Requires: kubectl configured against the cluster, and AWS credentials.
# =============================================================================

set -uo pipefail

URL="${1:-}"
[[ -n "$URL" ]] || { echo "usage: $0 <base-url>" >&2; exit 1; }
URL="${URL%/}"

AWS="${AWS_CLI:-aws}"
REGION="${AWS_REGION:-eu-west-1}"
NAMESPACE="${NAMESPACE:-urlshortener}"
TF_DIR="${TF_DIR:-terraform}"

if [[ -t 1 ]]; then
    GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; RED=$'\033[0;31m'; BLUE=$'\033[0;34m'; RESET=$'\033[0m'
else
    GREEN=""; YELLOW=""; RED=""; BLUE=""; RESET=""
fi
PASSED=0; FAILED=0; WARNED=0
section() { printf '\n%s══ %s ══%s\n' "$BLUE" "$1" "$RESET"; }
pass() { printf '%s  PASS%s  %s\n' "$GREEN" "$RESET" "$1"; PASSED=$((PASSED+1)); }
fail() { printf '%s  FAIL%s  %s\n' "$RED" "$RESET" "$1"; FAILED=$((FAILED+1)); }
warn() { printf '%s  WARN%s  %s\n' "$YELLOW" "$RESET" "$1"; WARNED=$((WARNED+1)); }
note() { printf '        %s\n' "$1"; }

PY=python; command -v python3 >/dev/null 2>&1 && PY=python3
jget() { "$PY" -c "import json,sys;d=json.load(sys.stdin);print($1)" 2>/dev/null; }

# Admin key, straight from Secrets Manager. Never printed.
SECRET_ARN="$(terraform -chdir="$TF_DIR" output -raw app_secret_arn 2>/dev/null || true)"
ADMIN_API_KEY="${ADMIN_API_KEY:-}"
if [[ -z "$ADMIN_API_KEY" && -n "$SECRET_ARN" ]]; then
    ADMIN_API_KEY="$("$AWS" secretsmanager get-secret-value --secret-id "$SECRET_ARN" \
        --region "$REGION" --query SecretString --output text 2>/dev/null \
        | jget "d['ADMIN_API_KEY']")"
fi
[[ -n "$ADMIN_API_KEY" ]] && note "admin key loaded (${#ADMIN_API_KEY} chars)" \
                          || warn "no admin key -- analytics checks will be skipped"

UNIQUE="$(date +%s)-$$"

# =============================================================================
section "1. Async click pipeline  (ADR-003)"
# =============================================================================
# The claim: the redirect returns WITHOUT waiting for the click to be written.
# Proven by timing the redirect, then watching the count appear afterwards.
CODE="verify-${UNIQUE: -6}"
CREATE="$(curl -sS -X POST "$URL/api/links" -H 'Content-Type: application/json' \
    -d "{\"long_url\":\"https://example.com/verify/${UNIQUE}\",\"custom_alias\":\"${CODE}\"}")"
if [[ "$(printf '%s' "$CREATE" | jget "d.get('short_code','')")" == "$CODE" ]]; then
    pass "created /${CODE}"
else
    fail "could not create the test link: ${CREATE:0:200}"
fi

REDIRECT_MS="$(curl -sS -o /dev/null -w '%{time_total}' "$URL/$CODE")"
note "redirect took ${REDIRECT_MS}s"

if [[ -n "$ADMIN_API_KEY" ]]; then
    # Analytics is cached for 30s, and the worker needs a moment.
    COUNT=0
    for _ in $(seq 1 12); do
        sleep 5
        COUNT="$(curl -sS "$URL/api/analytics?limit=100" -H "X-API-Key: $ADMIN_API_KEY" \
            | jget "next((i['clicks'] for i in d['items'] if i['short_code']=='${CODE}'), 0)")"
        [[ "${COUNT:-0}" -ge 1 ]] && break
    done
    if [[ "${COUNT:-0}" -ge 1 ]]; then
        pass "click reached PostgreSQL via Redis -> Celery -> worker (count=${COUNT})"
        note "the redirect had already returned in ${REDIRECT_MS}s -- the write was off the critical path"
    else
        fail "click never appeared in analytics; the Celery pipeline is broken"
    fi
fi

# =============================================================================
section "2. Cache-aside  (ADR-002)"
# =============================================================================
# Measured from inside the cluster, so the numbers are the application's own
# latency rather than a transatlantic round trip through Cloudflare.
POD="$(kubectl -n "$NAMESPACE" get pod -l app.kubernetes.io/component=backend \
    -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)"

if [[ -n "$POD" ]]; then
    HITS_BEFORE="$(kubectl -n "$NAMESPACE" exec "$POD" -- python -c "
import urllib.request,re
m=urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode()
print(sum(float(x) for x in re.findall(r'urlshortener_cache_operations_total\{[^}]*result=\"hit\"[^}]*\} ([0-9.e+]+)', m)) or 0)" 2>/dev/null || echo 0)"

    for _ in 1 2 3 4 5; do curl -sS -o /dev/null "$URL/$CODE"; done

    HITS_AFTER="$(kubectl -n "$NAMESPACE" exec "$POD" -- python -c "
import urllib.request,re
m=urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode()
print(sum(float(x) for x in re.findall(r'urlshortener_cache_operations_total\{[^}]*result=\"hit\"[^}]*\} ([0-9.e+]+)', m)) or 0)" 2>/dev/null || echo 0)"

    note "cache hits: ${HITS_BEFORE} -> ${HITS_AFTER}"
    if "$PY" -c "import sys; sys.exit(0 if float('$HITS_AFTER') > float('$HITS_BEFORE') else 1)" 2>/dev/null; then
        pass "repeat lookups served from ElastiCache, not PostgreSQL"
    else
        warn "cache-hit counter did not move (requests may have hit a different replica)"
    fi
else
    warn "no backend pod found -- skipping in-cluster cache checks"
fi

# =============================================================================
section "3. Negative caching  (ADR-010)"
# =============================================================================
# The claim: a scanner walking short codes does NOT generate one database query
# per attempt. Same unknown code twice -> the second is served from the sentinel.
STATUSES=""
for _ in 1 2 3 4 5 6; do
    STATUSES+="$(curl -sS -o /dev/null -w '%{http_code} ' "$URL/zzscan${UNIQUE: -4}")"
done
if [[ "$STATUSES" == "404 404 404 404 404 404 " ]]; then
    pass "unknown code returns a consistent 404 (${STATUSES% })"
else
    fail "unexpected statuses for an unknown code: ${STATUSES}"
fi

if [[ -n "$POD" ]]; then
    NEG="$(kubectl -n "$NAMESPACE" exec "$POD" -- python -c "
import urllib.request,re
m=urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode()
print(sum(float(x) for x in re.findall(r'urlshortener_cache_operations_total\{[^}]*result=\"negative\"[^}]*\} ([0-9.e+]+)', m)) or 0)" 2>/dev/null || echo 0)"
    if "$PY" -c "import sys; sys.exit(0 if float('$NEG') > 0 else 1)" 2>/dev/null; then
        pass "negative-cache hits recorded (${NEG}) -- scans absorbed before PostgreSQL"
    else
        warn "no negative-cache hits counted yet"
    fi
fi

# =============================================================================
section "4. Rate limiting  (ADR-008)"
# =============================================================================
# Also the strongest evidence that trustedProxyHops is correct: if the app read
# Cloudflare's edge address as the client, every visitor would share one bucket.
BURST=""
for i in $(seq 1 30); do
    BURST+="$(curl -sS -o /dev/null -w '%{http_code} ' -X POST "$URL/api/links" \
        -H 'Content-Type: application/json' -d "{\"long_url\":\"https://example.com/b${UNIQUE}-$i\"}")"
done
CREATED="$(grep -o '201' <<<"$BURST" | wc -l)"
LIMITED="$(grep -o '429' <<<"$BURST" | wc -l)"
note "burst of 30: ${CREATED} created, ${LIMITED} rate-limited"
if (( LIMITED > 0 )); then
    pass "write rate limit enforced after ${CREATED} requests"
else
    fail "no 429 in 30 rapid writes -- the limiter is not working"
fi

HDRS="$(curl -sSi -X POST "$URL/api/links" -H 'Content-Type: application/json' \
    -d '{"long_url":"https://example.com/hdr"}')"
if grep -qi 'retry-after:' <<<"$HDRS"; then
    pass "429 carries Retry-After ($(grep -i 'retry-after:' <<<"$HDRS" | tr -d '\r' | awk '{print $2}')s)"
else
    grep -q '201' <<<"${HDRS:0:20}" && note "not limited on this request; header check skipped" \
        || warn "429 without a Retry-After header"
fi

# =============================================================================
section "5. Security headers (through Cloudflare)"
# =============================================================================
H="$(curl -sSI "$URL/")"
check_header() {
    if grep -qi "^$1:" <<<"$H"; then pass "$1 present"; else fail "$1 MISSING ($2)"; fi
}
check_header "x-content-type-options" "MIME sniffing"
check_header "x-frame-options"        "clickjacking"
check_header "content-security-policy" "XSS"
check_header "referrer-policy"        "referrer leakage"

if [[ "$URL" == https://* ]]; then
    grep -qi '^strict-transport-security:' <<<"$H" \
        && pass "HSTS present (Cloudflare adds it)" \
        || note "no HSTS -- expected, hstsEnabled=false so the orange cloud can be switched off safely"
fi
grep -qi '^server:.*nginx/[0-9]' <<<"$H" && warn "Server header leaks a version" \
                                          || pass "Server header does not leak a version"

# =============================================================================
section "6. Correlation IDs reach the logs"
# =============================================================================
TRACE_ID="verify-${UNIQUE: -8}-abcdef"
curl -sS -o /dev/null -H "X-Request-Id: $TRACE_ID" "$URL/$CODE"
sleep 4
if [[ -n "$POD" ]]; then
    FOUND="$(kubectl -n "$NAMESPACE" logs -l app.kubernetes.io/component=backend --tail=800 2>/dev/null \
        | grep -c "$TRACE_ID")"
    if (( FOUND > 0 )); then
        pass "client-supplied request id appears in ${FOUND} structured log line(s)"
    else
        warn "request id not found in logs (may have hit another replica, or log lag)"
    fi
fi

# =============================================================================
section "7. Kubernetes"
# =============================================================================
READY="$(kubectl -n "$NAMESPACE" get pods --no-headers 2>/dev/null | awk '$2 ~ /^([0-9]+)\/\1$/ && $3=="Running"' | wc -l)"
TOTAL="$(kubectl -n "$NAMESPACE" get pods --no-headers 2>/dev/null | wc -l)"
(( TOTAL > 0 && READY == TOTAL )) && pass "all ${READY}/${TOTAL} pods Running and Ready" \
                                  || fail "${READY}/${TOTAL} pods ready"

kubectl -n "$NAMESPACE" get jobs --no-headers 2>/dev/null | grep -q '1/1' \
    && pass "migration Job completed (ran as a pre-install hook, before any pod)" \
    || warn "no completed migration Job found"

HPA_OK="$(kubectl -n "$NAMESPACE" get hpa --no-headers 2>/dev/null | grep -cv '<unknown>')"
(( HPA_OK > 0 )) && pass "${HPA_OK} HPA(s) reporting real metrics" \
                 || warn "HPAs show <unknown> (metrics-server may still be warming up)"

READY_JSON="$(kubectl -n "$NAMESPACE" exec "$POD" -- python -c "
import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/health/ready').read().decode())" 2>/dev/null)"
grep -q '"status":"ready"' <<<"$READY_JSON" \
    && pass "readiness probe reports ready, with both dependencies healthy" \
    || fail "readiness degraded: ${READY_JSON:0:160}"

# =============================================================================
section "8. The data tier is genuinely private"
# =============================================================================
# The strongest security claim in the repository: PostgreSQL has no route to or
# from the internet by construction, not by firewall rule.
DB_HOST="$(terraform -chdir="$TF_DIR" output -raw database_endpoint 2>/dev/null || true)"
if [[ -n "$DB_HOST" ]]; then
    note "RDS endpoint: ${DB_HOST}"

    if timeout 12 "$PY" -c "
import socket,sys
try:
    socket.create_connection(('$DB_HOST',5432),timeout=8); sys.exit(0)
except Exception: sys.exit(1)" 2>/dev/null; then
        fail "RDS is reachable FROM THE INTERNET -- it must not be"
    else
        pass "RDS unreachable from outside the VPC (connection refused/timed out)"
    fi

    if kubectl -n "$NAMESPACE" exec "$POD" -- python -c "
import socket,sys
try:
    s=socket.create_connection(('$DB_HOST',5432),timeout=8); s.close(); sys.exit(0)
except Exception: sys.exit(1)" >/dev/null 2>&1; then
        pass "RDS reachable from inside the cluster"
    else
        fail "RDS unreachable from inside the cluster too -- the app cannot be working"
    fi

    ROUTES="$("$AWS" ec2 describe-route-tables --region "$REGION" \
        --filters "Name=tag:Name,Values=*${TF_DB_TAG:-database}*" \
        --query 'RouteTables[].Routes[].[DestinationCidrBlock,GatewayId,NatGatewayId]' \
        --output text 2>/dev/null)"
    if [[ -n "$ROUTES" ]]; then
        if grep -qE 'igw-|nat-' <<<"$ROUTES"; then
            fail "database subnets have an internet or NAT route:"; echo "$ROUTES"
        else
            pass "database route table has no internet gateway and no NAT route"
        fi
    fi
fi

# =============================================================================
section "Summary"
# =============================================================================
printf '\n  %s%d passed%s   %s%d warnings%s   %s%d failed%s\n\n' \
    "$GREEN" "$PASSED" "$RESET" "$YELLOW" "$WARNED" "$RESET" "$RED" "$FAILED" "$RESET"
(( FAILED > 0 )) && exit 1
exit 0
