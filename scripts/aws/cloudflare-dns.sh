#!/usr/bin/env bash
# =============================================================================
# Cloudflare DNS upsert / delete.
#
#   ./scripts/aws/cloudflare-dns.sh upsert <hostname> <target>
#   ./scripts/aws/cloudflare-dns.sh delete <hostname>
#   ./scripts/aws/cloudflare-dns.sh get    <hostname>
#
# Called by deploy.sh (once the load balancer exists) and teardown.sh (before
# the stack is destroyed), so a throwaway environment gets a stable domain name
# and gives it back again.
#
# WHY A SCRIPT RATHER THAN external-dns
# -------------------------------------
# `external-dns` is the right answer for a long-lived cluster: a controller that
# watches Ingress objects and reconciles DNS continuously. It is the wrong
# answer for a cluster that exists for an hour -- it means provisioning a
# Cloudflare token INTO a cluster you are about to delete, and it cannot clean
# up after itself once the cluster is gone.
#
# Here the token stays in the deploy environment, never enters the cluster, and
# teardown removes the record explicitly.
#
# CONFIGURATION (environment only -- none of this belongs in the repo)
#   CLOUDFLARE_API_TOKEN   required, OR CLOUDFLARE_API_TOKEN_FILE. Scope the
#                          token to Zone:DNS:Edit on ONE zone.
#                          Do NOT use a Global API Key: those carry full account
#                          access and cannot be scoped or cheaply revoked.
#   CLOUDFLARE_API_TOKEN_FILE  optional, default ~/.cloudflare-token. Read only
#                          when the variable above is unset.
#   CLOUDFLARE_ZONE        optional, e.g. example.com. Auto-detected otherwise.
#   CLOUDFLARE_PROXIED     optional, default true. `true` puts the record behind
#                          Cloudflare (orange cloud), which also gives you HTTPS
#                          for free.
#
# EXIT CODES
#   0  success, or nothing to do
#   1  a real failure (bad token, API error, zone not found)
#   2  not configured -- CLOUDFLARE_API_TOKEN is unset
#
# 2 is distinct on purpose: deploy.sh treats "not configured" as "skip DNS",
# not as "the deployment failed".
# =============================================================================

set -uo pipefail

API="https://api.cloudflare.com/client/v4"
PROXIED="${CLOUDFLARE_PROXIED:-true}"

if [[ -t 1 ]]; then
    GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; RED=$'\033[0;31m'; RESET=$'\033[0m'
else
    GREEN=""; YELLOW=""; RED=""; RESET=""
fi
ok()   { printf '%s  OK%s    %s\n' "$GREEN" "$RESET" "$1"; }
warn() { printf '%s  WARN%s  %s\n' "$YELLOW" "$RESET" "$1"; }
die()  { printf '%s  FAIL%s  %s\n' "$RED" "$RESET" "$1" >&2; exit 1; }

# Windows Git Bash ships `python`; most CI images ship `python3`. Pick whichever
# actually executes rather than assuming either.
PY=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "" >/dev/null 2>&1; then
        PY="$candidate"; break
    fi
done
[[ -n "$PY" ]] || die "python is required to parse the Cloudflare API response"
command -v curl >/dev/null 2>&1 || die "curl is required"

# -----------------------------------------------------------------------------
# API plumbing
# -----------------------------------------------------------------------------
# The token travels in a header, read from a variable. It is never interpolated
# into a URL, a log line or an error message, and `curl -sS` (never -v) keeps it
# out of CI output.
cf() {
    local method="$1" path="$2" body="${3:-}"
    if [[ -n "$body" ]]; then
        curl -sS -X "$method" "${API}${path}" \
            -H "Authorization: Bearer ${CLOUDFLARE_API_TOKEN}" \
            -H "Content-Type: application/json" \
            --data "$body"
    else
        curl -sS -X "$method" "${API}${path}" \
            -H "Authorization: Bearer ${CLOUDFLARE_API_TOKEN}" \
            -H "Content-Type: application/json"
    fi
}

# Cloudflare answers HTTP 200 with a `"success": false` body on failure, so
# checking the status code alone silently accepts errors. Every response goes
# through one of these helpers, which check `success` first.

# Confirm success and emit nothing. Used for PATCH/POST/DELETE.
cf_assert_ok() {
    "$PY" -c '
import json, sys
try:
    payload = json.load(sys.stdin)
except ValueError:
    sys.exit("Cloudflare returned a non-JSON response")
if payload.get("success"):
    sys.exit(0)
errors = payload.get("errors") or [{"message": "unknown error"}]
sys.exit("; ".join(
    "{}: {}".format(e.get("code", "?"), e.get("message", "")) for e in errors
))'
}

# Print the `id` of the first result, or nothing when the list is empty.
cf_first_id() {
    "$PY" -c '
import json, sys
try:
    payload = json.load(sys.stdin)
except ValueError:
    sys.exit("Cloudflare returned a non-JSON response")
if not payload.get("success"):
    errors = payload.get("errors") or [{"message": "unknown error"}]
    sys.exit("; ".join(
        "{}: {}".format(e.get("code", "?"), e.get("message", "")) for e in errors
    ))
results = payload.get("result") or []
print(results[0]["id"] if results else "")'
}

# -----------------------------------------------------------------------------
# Zone resolution
# -----------------------------------------------------------------------------
# Cloudflare needs a zone id, not a domain name. With CLOUDFLARE_ZONE unset we
# list the account's zones and take the LONGEST that is a suffix of the
# hostname. Longest-suffix matters twice over: splitting on the last two labels
# gets `example.co.uk` wrong, and taking the first match gets it wrong when one
# account holds both `example.com` and `eu.example.com`.
resolve_zone_id() {
    local hostname="$1" zone="${CLOUDFLARE_ZONE:-}" id

    if [[ -n "$zone" ]]; then
        id="$(cf GET "/zones?name=${zone}" | cf_first_id)" \
            || die "could not list zones (is the token valid, with Zone:Read?)"
        [[ -n "$id" ]] || die "zone '${zone}' not found, or the token cannot see it"
        printf '%s' "$id"
        return 0
    fi

    id="$(cf GET "/zones?per_page=50" | "$PY" -c '
import json, sys
host = sys.argv[1]
try:
    payload = json.load(sys.stdin)
except ValueError:
    sys.exit("Cloudflare returned a non-JSON response")
if not payload.get("success"):
    errors = payload.get("errors") or [{"message": "unknown error"}]
    sys.exit("; ".join(
        "{}: {}".format(e.get("code", "?"), e.get("message", "")) for e in errors
    ))
matches = [
    z for z in payload.get("result") or []
    if host == z["name"] or host.endswith("." + z["name"])
]
if not matches:
    sys.exit(
        "no zone on this account matches {!r}. Set CLOUDFLARE_ZONE explicitly.".format(host)
    )
print(max(matches, key=lambda z: len(z["name"]))["id"])' "$hostname")" || exit 1

    printf '%s' "$id"
}

# Pick the record type from the shape of the target. This is what lets one
# script serve both the EKS load balancer (a hostname -> CNAME) and a single EC2
# box (an Elastic IP -> A) with no extra flag.
#
# The IPv6 test is "contains a colon", which is sound because a colon cannot
# appear in a hostname -- and getting it wrong would create a CNAME pointing at
# a literal address, which Cloudflare accepts and which then never resolves.
record_type_for() {
    if [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
        printf 'A'
    elif [[ "$1" == *:* ]]; then
        printf 'AAAA'
    else
        printf 'CNAME'
    fi
}

find_record_id() {
    cf GET "/zones/${1}/dns_records?name=${2}" | cf_first_id
}

build_record_body() {
    "$PY" -c '
import json, sys
rtype, name, content, ttl, proxied = sys.argv[1:6]
print(json.dumps({
    "type": rtype,
    "name": name,
    "content": content,
    "ttl": int(ttl),
    "proxied": proxied == "true",
    "comment": "managed by scripts/aws/cloudflare-dns.sh",
}))' "$@"
}

# -----------------------------------------------------------------------------
# Commands
# -----------------------------------------------------------------------------
cmd_upsert() {
    local hostname="$1" target="$2"
    local zone_id record_id rtype ttl body

    rtype="$(record_type_for "$target")"
    # TTL 1 means "automatic", and Cloudflare REQUIRES it on a proxied record --
    # an explicit TTL is rejected. Unproxied, 60s keeps propagation fast while
    # a deployment is being iterated on.
    if [[ "$PROXIED" == "true" ]]; then ttl=1; else ttl=60; fi

    zone_id="$(resolve_zone_id "$hostname")" || exit 1
    record_id="$(find_record_id "$zone_id" "$hostname")" \
        || die "could not query existing records for ${hostname}"

    body="$(build_record_body "$rtype" "$hostname" "$target" "$ttl" "$PROXIED")"

    if [[ -n "$record_id" ]]; then
        cf PATCH "/zones/${zone_id}/dns_records/${record_id}" "$body" | cf_assert_ok \
            || die "could not update ${hostname}"
        ok "updated ${rtype} ${hostname} -> ${target} (proxied=${PROXIED})"
    else
        cf POST "/zones/${zone_id}/dns_records" "$body" | cf_assert_ok \
            || die "could not create ${hostname}"
        ok "created ${rtype} ${hostname} -> ${target} (proxied=${PROXIED})"
    fi

    if [[ "$PROXIED" == "true" ]]; then
        cat <<EOF
        Cloudflare terminates TLS, so https://${hostname} works with no
        certificate on AWS. Set the zone's SSL/TLS mode to "Flexible", because
        the origin serves plain HTTP.

        NOTE: Flexible leaves the Cloudflare-to-origin leg UNENCRYPTED across
        the public internet. Acceptable for a test; use Full (strict) with a
        real certificate for anything else.
EOF
    fi
}

cmd_delete() {
    local hostname="$1" zone_id record_id

    zone_id="$(resolve_zone_id "$hostname")" || exit 1
    record_id="$(find_record_id "$zone_id" "$hostname")" \
        || die "could not query existing records for ${hostname}"

    if [[ -z "$record_id" ]]; then
        ok "no record for ${hostname} (already gone)"
        return 0
    fi

    cf DELETE "/zones/${zone_id}/dns_records/${record_id}" | cf_assert_ok \
        || die "could not delete ${hostname}"
    ok "deleted record for ${hostname}"
}

cmd_get() {
    local hostname="$1" zone_id
    zone_id="$(resolve_zone_id "$hostname")" || exit 1
    cf GET "/zones/${zone_id}/dns_records?name=${hostname}" | "$PY" -c '
import json, sys
payload = json.load(sys.stdin)
if not payload.get("success"):
    sys.exit("lookup failed")
results = payload.get("result") or []
if not results:
    print("(no record)")
else:
    r = results[0]
    print("{} {} -> {} proxied={}".format(
        r["type"], r["name"], r["content"], r["proxied"]))'
}

# -----------------------------------------------------------------------------
# Read the token from a file when it is not in the environment.
#
# This is the `*_FILE` convention Docker, Compose and systemd all use for
# secrets, and it exists here for a practical reason: an environment variable
# has to be set before a long-running process starts, whereas a file can appear
# at any point before it is read. That lets a 25-minute infrastructure build run
# in parallel with someone going off to mint an API token.
#
# It also keeps the token out of the process table and out of shell history --
# both of which `CLOUDFLARE_API_TOKEN=... command` would expose.
load_token_from_file() {
    local file="${CLOUDFLARE_API_TOKEN_FILE:-$HOME/.cloudflare-token}"
    [[ -r "$file" ]] || return 1

    # Strip whitespace and any trailing newline an editor added; a token with a
    # stray \n produces a 400 that reads like an invalid credential.
    CLOUDFLARE_API_TOKEN="$(tr -d '[:space:]' < "$file")"
    [[ -n "$CLOUDFLARE_API_TOKEN" ]] || return 1
    export CLOUDFLARE_API_TOKEN
}

main() {
    local action="${1:-}"

    if [[ -z "${CLOUDFLARE_API_TOKEN:-}" ]]; then
        load_token_from_file || {
            warn "no CLOUDFLARE_API_TOKEN and no readable ${CLOUDFLARE_API_TOKEN_FILE:-$HOME/.cloudflare-token} -- skipping DNS"
            exit 2
        }
    fi

    case "$action" in
        upsert)
            [[ $# -eq 3 ]] || die "usage: $0 upsert <hostname> <target>"
            cmd_upsert "$2" "$3"
            ;;
        delete)
            [[ $# -eq 2 ]] || die "usage: $0 delete <hostname>"
            cmd_delete "$2"
            ;;
        get)
            [[ $# -eq 2 ]] || die "usage: $0 get <hostname>"
            cmd_get "$2"
            ;;
        *)
            cat >&2 <<EOF
usage: $0 {upsert|delete|get} <hostname> [target]

  upsert <hostname> <target>   create or update; A for an IPv4 target, CNAME otherwise
  delete <hostname>            remove the record
  get    <hostname>            print the current record

environment:
  CLOUDFLARE_API_TOKEN   required, scoped to Zone:DNS:Edit
  CLOUDFLARE_ZONE        optional, auto-detected by longest suffix match
  CLOUDFLARE_PROXIED     optional, default true
EOF
            exit 1
            ;;
    esac
}

main "$@"
