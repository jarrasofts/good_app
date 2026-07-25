# =============================================================================
# GitHub Actions -> AWS, without a long-lived access key.
#
# This is the piece that turns .github/workflows/deploy.yml from a plausible
# script into something that can actually run. Without it the workflow's
# `preflight` job finds no role ARN, skips every downstream job, and reports
# success -- a green badge for a deployment that never happened.
#
# HOW IT WORKS
# ------------
# GitHub mints a short-lived OIDC token for a workflow job and AWS exchanges it
# for temporary credentials. Nothing long-lived is stored in GitHub: there is no
# AWS_SECRET_ACCESS_KEY to leak, rotate, or find in a log four months later.
#
# THE SUBJECT CLAIM IS THE WHOLE SECURITY MODEL
# ---------------------------------------------
# The trust policy below is the only thing standing between this role and any
# other GitHub repository on the internet. `token.actions.githubusercontent.com`
# is a SHARED issuer -- every Actions workflow on GitHub gets a token from it.
# An `aud`-only condition would let *anyone's* repository assume this role.
#
# So the `sub` condition is mandatory, and its exact shape matters:
#
#   job WITHOUT `environment:`  ->  repo:OWNER/REPO:ref:refs/heads/main
#   job WITH    `environment:`  ->  repo:OWNER/REPO:environment:staging
#
# The deploy jobs all declare `environment:`, so the ref form never appears and
# granting it would only widen the trust for no benefit. Scoping to the
# environment is also strictly stronger than scoping to the branch: a GitHub
# Environment can carry required reviewers, so "who may assume this role" and
# "who may approve a production deploy" become the same control.
# =============================================================================

variable "github_repository" {
  description = <<-DESC
    The owner/name of the repository allowed to assume the deploy role, e.g.
    "acme/urlshortener". Empty disables GitHub OIDC entirely -- the resources in
    this file are not created and the Deploy workflow keeps skipping.
  DESC
  type        = string
  default     = ""

  validation {
    # A bare repository name would silently produce a `sub` that matches
    # nothing, and the failure would surface as an opaque STS error inside a
    # deploy job rather than at plan time.
    condition     = var.github_repository == "" || can(regex("^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$", var.github_repository))
    error_message = "github_repository must be in OWNER/REPO form, or empty to disable."
  }
}

variable "github_owner_id" {
  description = <<-DESC
    Numeric ID of the repository owner, e.g. "181700065". Required whenever
    GitHub issues IMMUTABLE subject claims -- see the long note below. Find it
    with: gh api repos/OWNER/REPO --jq .owner.id
  DESC
  type        = string
  default     = ""
}

variable "github_repository_id" {
  description = <<-DESC
    Numeric ID of the repository, e.g. "1311908874". Find it with:
    gh api repos/OWNER/REPO --jq .id
  DESC
  type        = string
  default     = ""
}

variable "github_deploy_environments" {
  description = <<-DESC
    GitHub Environment names permitted to assume the deploy role. Must match the
    `environment:` names in deploy.yml exactly -- the subject claim is compared
    as a literal string, so "Staging" does not match "staging".
  DESC
  type        = list(string)
  default     = ["staging", "production"]
}

variable "create_github_oidc_provider" {
  description = <<-DESC
    Create the IAM OIDC provider for GitHub. An AWS account may only have ONE
    provider per issuer URL, so set this to false in a second stack sharing the
    same account and pass the existing ARN via github_oidc_provider_arn.
  DESC
  type        = bool
  default     = true
}

variable "github_oidc_provider_arn" {
  description = "Existing GitHub OIDC provider ARN, used when create_github_oidc_provider is false."
  type        = string
  default     = ""
}

locals {
  github_oidc_enabled = var.github_repository != ""

  github_oidc_provider_arn = local.github_oidc_enabled ? (
    var.create_github_oidc_provider
    ? aws_iam_openid_connect_provider.github[0].arn
    : var.github_oidc_provider_arn
  ) : ""

  github_owner     = local.github_oidc_enabled ? split("/", var.github_repository)[0] : ""
  github_repo_name = local.github_oidc_enabled ? split("/", var.github_repository)[1] : ""

  # IMMUTABLE SUBJECT CLAIMS -- the thing that makes every first attempt fail.
  #
  # Every guide, and GitHub's own documentation, shows the subject as
  #
  #     repo:OWNER/REPO:environment:NAME
  #
  # This repository's tokens actually carry
  #
  #     repo:OWNER@181700065/REPO@1311908874:environment:NAME
  #
  # with the owner's and repository's numeric IDs embedded. AWS answers the
  # mismatch with "Not authorized to perform sts:AssumeRoleWithWebIdentity" and
  # says nothing about which condition failed -- the same error it returns for a
  # role that does not exist, which is what makes this so slow to diagnose. The
  # only reliable way to see it is to decode the token's claims inside the job.
  #
  # The IDs exist because names are recyclable and IDs are not. Rename a
  # repository and someone else may register the old name; a policy matching on
  # the name alone would then trust their repository. Pinning the ID closes
  # that, so this form is strictly better -- it is just undocumented in most
  # places and invisible until it fails.
  github_repo_selector = (
    var.github_owner_id != "" && var.github_repository_id != ""
    ? format(
      "%s@%s/%s@%s",
      local.github_owner, var.github_owner_id,
      local.github_repo_name, var.github_repository_id,
    )
    : var.github_repository
  )

  github_subject_claims = [
    for environment in var.github_deploy_environments :
    "repo:${local.github_repo_selector}:environment:${environment}"
  ]
}

# -----------------------------------------------------------------------------
# The identity provider
# -----------------------------------------------------------------------------
resource "aws_iam_openid_connect_provider" "github" {
  count = local.github_oidc_enabled && var.create_github_oidc_provider ? 1 : 0

  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]

  # Since mid-2023 AWS validates this endpoint against its own trust store and
  # the thumbprint is effectively vestigial -- but the API still requires one,
  # and omitting it fails. These are GitHub's published intermediate-CA
  # thumbprints; both are listed because GitHub has rotated between them.
  thumbprint_list = [
    "6938fd4d98bab03faadb97b34396831e3780aea1",
    "1c58a3a8518e8759bf075b76b750d4f2df264fcd",
  ]

  tags = local.tags
}

# -----------------------------------------------------------------------------
# The role the workflow assumes
# -----------------------------------------------------------------------------
data "aws_iam_policy_document" "github_deploy_assume" {
  count = local.github_oidc_enabled ? 1 : 0

  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.github_oidc_provider_arn]
    }

    # Without this the role would trust every GitHub repository in existence.
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    # StringEquals, not StringLike: no wildcards. `repo:acme/app*` would also
    # match `repo:acme/app-evil-fork`, which an attacker can create.
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = local.github_subject_claims
    }
  }
}

resource "aws_iam_role" "github_deploy" {
  count = local.github_oidc_enabled ? 1 : 0

  name        = "${local.name}-gha-deploy"
  description = "Assumed by GitHub Actions via OIDC to deploy ${local.name}"

  assume_role_policy = data.aws_iam_policy_document.github_deploy_assume[0].json

  # A deploy should take minutes. An hour-long session that leaks is an hour of
  # cluster-admin; the default is 1h and there is no reason to keep it.
  max_session_duration = 3600

  tags = local.tags
}

# -----------------------------------------------------------------------------
# What it may do in AWS
#
# Deliberately narrow: this role talks to EKS and ECR and reads exactly one
# secret. It cannot create infrastructure -- Terraform does that, from a
# different identity. A compromised deploy role can ship a bad image; it cannot
# stand up an EC2 fleet or read another application's secrets.
# -----------------------------------------------------------------------------
data "aws_iam_policy_document" "github_deploy" {
  count = local.github_oidc_enabled ? 1 : 0

  # `aws eks update-kubeconfig` needs the endpoint and CA. Note this grants no
  # Kubernetes permission whatsoever -- that comes from the access entry below.
  statement {
    sid       = "DescribeCluster"
    effect    = "Allow"
    actions   = ["eks:DescribeCluster"]
    resources = [module.eks.cluster_arn]
  }

  # GetAuthorizationToken cannot be scoped to a repository: the token is
  # account-wide by design, so "*" here is the only expressible form.
  statement {
    sid       = "EcrLogin"
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  # Pull *and* push: the deploy promotes the CI-built image from ghcr.io into
  # ECR by copying the manifest, so it writes to these two repositories only.
  statement {
    sid    = "EcrPushPull"
    effect = "Allow"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:DescribeImages",
      "ecr:GetDownloadUrlForLayer",
      "ecr:InitiateLayerUpload",
      "ecr:ListImages",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = [
      aws_ecr_repository.backend.arn,
      aws_ecr_repository.frontend.arn,
    ]
  }

  # The post-deploy smoke test needs the admin API key. Reading it here rather
  # than copying it into a GitHub secret keeps ONE source of truth: rotating the
  # secret in AWS rotates it for the pipeline too, with nothing to remember.
  statement {
    sid       = "ReadAppSecret"
    effect    = "Allow"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.app.arn]
  }
}

resource "aws_iam_role_policy" "github_deploy" {
  count = local.github_oidc_enabled ? 1 : 0

  name   = "${local.name}-gha-deploy"
  role   = aws_iam_role.github_deploy[0].id
  policy = data.aws_iam_policy_document.github_deploy[0].json
}

# -----------------------------------------------------------------------------
# What it may do in Kubernetes
#
# This is the step people miss. Assuming an IAM role gets you *authenticated* to
# the EKS API and nothing more -- every request still returns 403 until the
# principal is mapped to Kubernetes RBAC. Before EKS access entries that meant
# hand-editing the aws-auth ConfigMap, which is why so many pipelines fail here
# with "error: You must be logged in to the server (Unauthorized)".
# -----------------------------------------------------------------------------
resource "aws_eks_access_entry" "github_deploy" {
  count = local.github_oidc_enabled ? 1 : 0

  cluster_name  = module.eks.cluster_name
  principal_arn = aws_iam_role.github_deploy[0].arn
  type          = "STANDARD"

  tags = local.tags
}

resource "aws_eks_access_policy_association" "github_deploy" {
  count = local.github_oidc_enabled ? 1 : 0

  cluster_name = module.eks.cluster_name

  # BROADER THAN IT SHOULD EVENTUALLY BE, and worth stating plainly.
  #
  # Cluster admin is what `helm upgrade --install --create-namespace` needs in
  # the general case: creating a namespace is a cluster-scoped write, and the
  # chart's PodDisruptionBudgets and NetworkPolicies are read cluster-wide
  # during diffing.
  #
  # The tighter configuration -- and the right one once namespace lifecycle is
  # owned by Terraform rather than by Helm -- is AmazonEKSAdminPolicy with
  # access_scope type = "namespace", which confines the role to the application
  # namespace and makes a compromised pipeline unable to touch kube-system.
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
  principal_arn = aws_iam_role.github_deploy[0].arn

  access_scope {
    type = "cluster"
  }

  depends_on = [aws_eks_access_entry.github_deploy]
}

# -----------------------------------------------------------------------------
# Outputs -- what to paste into the repository's secrets
# -----------------------------------------------------------------------------
output "github_deploy_role_arn" {
  description = "Set as the AWS_STAGING_DEPLOY_ROLE_ARN / AWS_PRODUCTION_DEPLOY_ROLE_ARN repository secret."
  value       = local.github_oidc_enabled ? aws_iam_role.github_deploy[0].arn : ""
}

output "github_oidc_setup" {
  description = "The exact gh commands that finish wiring the pipeline up."
  # A heredoc cannot be an operand of the conditional operator, hence join().
  value = local.github_oidc_enabled ? join("\n", [
    format("gh secret set AWS_STAGING_DEPLOY_ROLE_ARN --body %q", aws_iam_role.github_deploy[0].arn),
    format("gh secret set EKS_STAGING_CLUSTER_NAME --body %q", module.eks.cluster_name),
  ]) : "GitHub OIDC is disabled (github_repository is empty)."
}
