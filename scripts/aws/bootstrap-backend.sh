#!/usr/bin/env bash
# =============================================================================
# Create the S3 bucket that holds Terraform state.
#
#   ./scripts/aws/bootstrap-backend.sh [region]
#
# This is the one piece of infrastructure Terraform cannot create for itself --
# the chicken-and-egg problem of remote state. It is deliberately a tiny,
# separate, idempotent script rather than a second Terraform root module,
# because a state bucket managed by Terraform in its own state is a bootstrap
# loop nobody enjoys unpicking.
#
# Cost: effectively zero. A few KB of S3 storage, well inside the free tier.
#
# The bucket is created with:
#   * versioning        -- so a corrupted or truncated state file is recoverable
#   * encryption        -- state contains generated database passwords
#   * public access off -- all four block settings, not just the obvious one
#
# Native S3 locking (Terraform >= 1.9, `use_lockfile`) means no DynamoDB table.
# =============================================================================

set -euo pipefail

AWS="${AWS_CLI:-aws}"
REGION="${1:-${AWS_REGION:-eu-west-1}}"

if [[ -t 1 ]]; then
    GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; RED=$'\033[0;31m'; RESET=$'\033[0m'
else
    GREEN=""; YELLOW=""; RED=""; RESET=""
fi

info() { printf '%s\n' "  $*"; }
ok()   { printf '%s  OK%s    %s\n' "$GREEN" "$RESET" "$1"; }
warn() { printf '%s  WARN%s  %s\n' "$YELLOW" "$RESET" "$1"; }
die()  { printf '%s  FAIL%s  %s\n' "$RED" "$RESET" "$1" >&2; exit 1; }

command -v "$AWS" >/dev/null 2>&1 || die "AWS CLI not found. Set AWS_CLI to its full path."

ACCOUNT_ID="$("$AWS" sts get-caller-identity --query Account --output text)" \
    || die "No valid AWS credentials. Run 'aws configure' first."

# The account id makes the name globally unique without needing a random
# suffix, which keeps the script idempotent -- re-running it finds the same
# bucket rather than creating a second one.
BUCKET="urlshortener-tfstate-${ACCOUNT_ID}-${REGION}"

info "Account:  ${ACCOUNT_ID}"
info "Region:   ${REGION}"
info "Bucket:   ${BUCKET}"
echo

if "$AWS" s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then
    ok "bucket already exists (nothing to do)"
else
    # us-east-1 is the one region that rejects a LocationConstraint. Every other
    # region requires it. This asymmetry has broken more bootstrap scripts than
    # any other single AWS quirk.
    if [[ "$REGION" == "us-east-1" ]]; then
        "$AWS" s3api create-bucket --bucket "$BUCKET" --region "$REGION" >/dev/null
    else
        "$AWS" s3api create-bucket \
            --bucket "$BUCKET" \
            --region "$REGION" \
            --create-bucket-configuration "LocationConstraint=${REGION}" >/dev/null
    fi
    ok "bucket created"
fi

# Versioning: state corruption is recoverable only if an older version survives.
"$AWS" s3api put-bucket-versioning \
    --bucket "$BUCKET" \
    --versioning-configuration Status=Enabled >/dev/null
ok "versioning enabled"

# State holds the generated RDS password and the Redis auth token in plaintext.
"$AWS" s3api put-bucket-encryption \
    --bucket "$BUCKET" \
    --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"},"BucketKeyEnabled":true}]}' >/dev/null
ok "default encryption enabled"

# All four settings. Setting only BlockPublicAcls leaves policy-based public
# access wide open, which is exactly how "private" state buckets end up indexed.
"$AWS" s3api put-public-access-block \
    --bucket "$BUCKET" \
    --public-access-block-configuration \
    "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true" >/dev/null
ok "public access blocked (all four settings)"

# Old state versions accumulate forever otherwise. 90 days is long enough to
# recover from any mistake anyone notices.
"$AWS" s3api put-bucket-lifecycle-configuration \
    --bucket "$BUCKET" \
    --lifecycle-configuration '{
      "Rules": [{
        "ID": "expire-old-state-versions",
        "Status": "Enabled",
        "Filter": {"Prefix": ""},
        "NoncurrentVersionExpiration": {"NoncurrentDays": 90},
        "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}
      }]
    }' >/dev/null
ok "lifecycle policy applied (old versions expire after 90 days)"

echo
info "Initialise Terraform against it with:"
echo
cat <<EOF
  terraform -chdir=terraform init \\
    -backend-config="bucket=${BUCKET}" \\
    -backend-config="key=ephemeral/terraform.tfstate" \\
    -backend-config="region=${REGION}"
EOF
echo

# Emitted for the deploy script to consume, so the bucket name is never
# transcribed by hand.
echo "TF_STATE_BUCKET=${BUCKET}"
