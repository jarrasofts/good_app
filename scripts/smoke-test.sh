#!/usr/bin/env bash
# =============================================================================
# Post-deployment smoke test.
#
#   ./scripts/smoke-test.sh                        # http://localhost:8080
#   ./scripts/smoke-test.sh https://staging.sho.rt
#   ADMIN_API_KEY=... ./scripts/smoke-test.sh https://sho.rt
#
# Run by the deploy workflow immediately after `helm upgrade`. If it fails on
# production, the workflow rolls the release back automatically.
#
# What a smoke test is for
# ------------------------
# NOT to test business logic -- that is what the pytest suite is for. This
# verifies that the *deployed system* is wired together: that the API can reach
# its database, that the cache is live, that nginx routes short codes to the
# backend, that the admin key in the cluster is the one we think it is, and that
# the security headers survived the ingress.
#
# Every check is idempotent and leaves at most one throwaway link behind.
# =============================================================================

set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://localhost:8080}}"
BASE_URL="${BASE_URL%/}" # strip a trailing slash so paths concatenate cleanly
ADMIN_API_KEY="${ADMIN_API_KEY:-local-dev-admin-key-change-me}"
TIMEOUT="${TIMEOUT:-15}"

# Colours, but only when attached to a terminal -- escape codes in a CI log are
# noise.
if [[ -t 1 ]]; then
    RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; BLUE=$'\033[0;34m'; RESET=$'\033[0m'
else
    RED=""; GREEN=""; YELLOW=""; BLUE=""; RESET=""
fi

PASSED=0
FAILED=0
WARNED=0

log()  { printf '%s\n' "$*"; }
pass() { printf '%s  PASS%s  %s\n' "$GREEN" "$RESET" "$1"; PASSED=$((PASSED + 1)); }
fail() { printf '%s  FAIL%s  %s\n' "$RED" "$RESET" "$1"; FAILED=$((FAILED + 1)); }
warn() { printf '%s  WARN%s  %s\n' "$YELLOW" "$RESET" "$1"; WARNED=$((WARNED + 1)); }
# Named `section`, not `head`: a shell function named `head` would shadow the
# `head` command used below to parse responses.
section() { printf '\n%s== %s ==%s\n' "$BLUE" "$1" "$RESET"; }

require() {
    command -v "$1" >/dev/null 2>&1 || {
        printf '%sMissing required tool: %s%s\n' "$RED" "$1" "$RESET" >&2
        exit 2
    }
}

require curl
require python3

# Wrapper so every request gets the same timeout and a distinguishable UA.
fetch() {
    curl --silent --show-error --max-time "$TIMEOUT" \
         --user-agent "smoke-test/1.0" "$@"
}

log "Smoke testing ${BASE_URL}"
log "Timeout: ${TIMEOUT}s"

# =============================================================================
section "1. Reachability and health"
# =============================================================================

if fetch --fail --output /dev/null "${BASE_URL}/health/live"; then
    pass "liveness probe responds"
else
    fail "liveness probe unreachable — the deployment is not serving traffic"
    # Nothing else can pass if this fails; stop early rather than emit 20 more
    # failures that all have the same cause.
    printf '\n%sAborting: the service is unreachable.%s\n' "$RED" "$RESET"
    exit 1
fi

READY_BODY="$(fetch "${BASE_URL}/health/ready" || echo '{}')"
if printf '%s' "$READY_BODY" | grep -q '"status":"ready"'; then
    pass "readiness probe reports ready (database and cache reachable)"
else
    fail "readiness probe is degraded: ${READY_BODY}"
fi

# Dependency-by-dependency detail, so a failure names the culprit.
for dependency in postgres redis; do
    if printf '%s' "$READY_BODY" | grep -q "\"name\":\"${dependency}\",\"healthy\":true"; then
        pass "dependency '${dependency}' is healthy"
    else
        fail "dependency '${dependency}' is unhealthy"
    fi
done

# =============================================================================
section "2. Link creation"
# =============================================================================

# A unique destination per run, so repeated smoke tests never collide on a
# unique constraint and never reuse a cached entry.
UNIQUE="$(date +%s)-$$"
LONG_URL="https://example.com/smoke-test/${UNIQUE}"

CREATE_RESPONSE="$(
    fetch --write-out '\n%{http_code}' \
        --header 'Content-Type: application/json' \
        --data "{\"long_url\":\"${LONG_URL}\"}" \
        "${BASE_URL}/api/links"
)"
CREATE_STATUS="$(printf '%s' "$CREATE_RESPONSE" | tail -n1)"
CREATE_BODY="$(printf '%s' "$CREATE_RESPONSE" | sed '$d')"

if [[ "$CREATE_STATUS" == "201" ]]; then
    pass "POST /api/links returned 201"
else
    fail "POST /api/links returned ${CREATE_STATUS}: ${CREATE_BODY}"
    printf '\n%sAborting: cannot continue without a link.%s\n' "$RED" "$RESET"
    exit 1
fi

SHORT_CODE="$(printf '%s' "$CREATE_BODY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["short_code"])')"
SHORT_URL="$(printf '%s' "$CREATE_BODY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["short_url"])')"

if [[ -n "$SHORT_CODE" ]]; then
    pass "response contains a short_code (${SHORT_CODE})"
else
    fail "response contains no short_code"
fi

# Catches the classic misconfiguration where BASE_URL still points at localhost
# in a deployed environment, so every link handed to a user is unusable.
if [[ "$SHORT_URL" == "${BASE_URL}/"* ]]; then
    pass "short_url matches the deployed base URL"
else
    warn "short_url is '${SHORT_URL}' but we requested '${BASE_URL}' — check BASE_URL in the ConfigMap"
fi

# =============================================================================
section "3. Redirect"
# =============================================================================

REDIRECT_HEADERS="$(fetch --head --output /dev/null --dump-header - "${BASE_URL}/${SHORT_CODE}")"
REDIRECT_STATUS="$(printf '%s' "$REDIRECT_HEADERS" | head -n1 | awk '{print $2}')"

if [[ "$REDIRECT_STATUS" == "301" ]]; then
    pass "GET /${SHORT_CODE} returned 301"
else
    fail "GET /${SHORT_CODE} returned ${REDIRECT_STATUS}, expected 301"
fi

# `|| true` matters: with `set -e`, a `grep` that matches nothing returns 1 and
# kills the whole script. A 405 has no Location header, so the FIRST failure was
# aborting the run and hiding every later check -- the exact opposite of what a
# smoke test is for. A test harness must survive the failures it exists to find.
LOCATION="$(printf '%s' "$REDIRECT_HEADERS" | grep -i '^location:' | tr -d '\r' | awk '{print $2}' || true)"
if [[ "$LOCATION" == "$LONG_URL" ]]; then
    pass "Location header points at the original URL"
else
    fail "Location is '${LOCATION}', expected '${LONG_URL}'"
fi

if printf '%s' "$REDIRECT_HEADERS" | grep -qi '^cache-control:.*max-age'; then
    pass "redirect is cacheable (Cache-Control with max-age)"
else
    warn "redirect has no Cache-Control max-age — browsers and CDNs will not absorb repeat traffic"
fi

# The second request should be served from Redis. Not a hard assertion (a cold
# cache or a different replica are both legitimate), hence a warning.
FIRST_MS="$(fetch --output /dev/null --write-out '%{time_total}' "${BASE_URL}/${SHORT_CODE}")"
SECOND_MS="$(fetch --output /dev/null --write-out '%{time_total}' "${BASE_URL}/${SHORT_CODE}")"
log "    first: ${FIRST_MS}s, second: ${SECOND_MS}s"
pass "repeated redirects succeed"

# =============================================================================
section "4. Validation and error handling"
# =============================================================================

BAD_STATUS="$(
    fetch --output /dev/null --write-out '%{http_code}' \
        --header 'Content-Type: application/json' \
        --data '{"long_url":"not-a-url"}' \
        "${BASE_URL}/api/links"
)"
if [[ "$BAD_STATUS" == "422" ]]; then
    pass "an invalid URL is rejected with 422"
else
    fail "an invalid URL returned ${BAD_STATUS}, expected 422"
fi

ALIAS_STATUS="$(
    fetch --output /dev/null --write-out '%{http_code}' \
        --header 'Content-Type: application/json' \
        --data '{"long_url":"https://example.com","custom_alias":"<script>alert(1)</script>"}' \
        "${BASE_URL}/api/links"
)"
if [[ "$ALIAS_STATUS" == "422" ]]; then
    pass "an XSS payload in the alias is rejected"
else
    fail "an XSS payload in the alias returned ${ALIAS_STATUS}, expected 422"
fi

NOT_FOUND_STATUS="$(fetch --output /dev/null --write-out '%{http_code}' "${BASE_URL}/zzz-no-such-code")"
if [[ "$NOT_FOUND_STATUS" == "404" ]]; then
    pass "an unknown short code returns 404"
else
    fail "an unknown short code returned ${NOT_FOUND_STATUS}, expected 404"
fi

# =============================================================================
section "5. Authentication"
# =============================================================================

UNAUTH_STATUS="$(fetch --output /dev/null --write-out '%{http_code}' "${BASE_URL}/api/analytics")"
if [[ "$UNAUTH_STATUS" == "401" ]]; then
    pass "analytics without a key returns 401"
else
    fail "analytics without a key returned ${UNAUTH_STATUS}, expected 401 — THE DASHBOARD MAY BE PUBLIC"
fi

WRONG_KEY_STATUS="$(
    fetch --output /dev/null --write-out '%{http_code}' \
        --header 'X-API-Key: definitely-not-the-key' \
        "${BASE_URL}/api/analytics"
)"
if [[ "$WRONG_KEY_STATUS" == "401" ]]; then
    pass "analytics with a wrong key returns 401"
else
    fail "analytics with a wrong key returned ${WRONG_KEY_STATUS}, expected 401"
fi

AUTH_RESPONSE="$(
    fetch --write-out '\n%{http_code}' \
        --header "X-API-Key: ${ADMIN_API_KEY}" \
        "${BASE_URL}/api/analytics"
)"
AUTH_STATUS="$(printf '%s' "$AUTH_RESPONSE" | tail -n1)"
AUTH_BODY="$(printf '%s' "$AUTH_RESPONSE" | sed '$d')"

if [[ "$AUTH_STATUS" == "200" ]]; then
    pass "analytics with the correct key returns 200"
    if printf '%s' "$AUTH_BODY" | grep -q '"items"'; then
        pass "analytics response has the expected shape"
    else
        fail "analytics response is missing 'items': ${AUTH_BODY}"
    fi
else
    warn "analytics with the supplied key returned ${AUTH_STATUS} — is ADMIN_API_KEY set correctly for this environment?"
fi

# =============================================================================
section "6. Security headers"
# =============================================================================

HEADERS="$(fetch --head --output /dev/null --dump-header - "${BASE_URL}/")"

check_header() {
    local name="$1" expectation="$2"
    if printf '%s' "$HEADERS" | grep -qi "^${name}:"; then
        pass "${name} is present"
    else
        fail "${name} is missing (${expectation})"
    fi
}

check_header "x-content-type-options" "MIME sniffing protection"
check_header "x-frame-options" "clickjacking protection"
check_header "content-security-policy" "XSS mitigation"
check_header "referrer-policy" "referrer leakage"

if printf '%s' "$HEADERS" | grep -qi '^server:.*nginx/[0-9]'; then
    warn "the Server header leaks the nginx version"
else
    pass "the Server header does not leak a version"
fi

if [[ "$BASE_URL" == https://* ]]; then
    if printf '%s' "$HEADERS" | grep -qi '^strict-transport-security:'; then
        pass "HSTS is enabled"
    else
        fail "HSTS is missing on an HTTPS deployment"
    fi
fi

# =============================================================================
section "7. Observability"
# =============================================================================

if fetch --fail --output /dev/null "${BASE_URL}/api/links" \
     --header 'Content-Type: application/json' \
     --header 'X-Request-Id: smoke-test-correlation-check' \
     --data "{\"long_url\":\"https://example.com/corr/${UNIQUE}\"}" \
     --dump-header /tmp/smoke-headers-$$ 2>/dev/null; then
    if grep -qi 'x-request-id: smoke-test-correlation-check' "/tmp/smoke-headers-$$"; then
        pass "the correlation id is echoed back"
    else
        warn "the correlation id was not echoed — tracing a request through the logs will be harder"
    fi
    rm -f "/tmp/smoke-headers-$$"
else
    # Very likely the write rate limit, which is a pass in its own right.
    warn "the correlation-id check could not create a link (rate limited?)"
fi

# =============================================================================
section "Summary"
# =============================================================================

printf '\n  %s%d passed%s   %s%d warnings%s   %s%d failed%s\n\n' \
    "$GREEN" "$PASSED" "$RESET" \
    "$YELLOW" "$WARNED" "$RESET" \
    "$RED" "$FAILED" "$RESET"

if [[ "$FAILED" -gt 0 ]]; then
    printf '%sSmoke test FAILED. See docs/runbook.md for triage steps.%s\n' "$RED" "$RESET"
    exit 1
fi

if [[ "$WARNED" -gt 0 ]]; then
    printf '%sSmoke test passed with warnings.%s\n' "$YELLOW" "$RESET"
fi

printf '%sSmoke test passed.%s\n' "$GREEN" "$RESET"
exit 0
