# =============================================================================
# EPHEMERAL profile — deploy, verify, destroy.
#
#   Purpose: prove the real production architecture (EKS + RDS + ElastiCache,
#   private data tier, no public route to the database) actually works on real
#   AWS, then tear it all down.
#
#   Expected cost: about $0.45/hour, so a 4-hour verification run is under $2.
#
#           EKS control plane   $0.10/hr   (fixed, the largest single item)
#           2x t4g.small SPOT   ~$0.01/hr
#           NAT gateway         $0.045/hr
#           RDS db.t4g.micro    ~$0.016/hr
#           ElastiCache micro   ~$0.016/hr
#           NLB (ingress)       ~$0.025/hr
#           EBS + logs          ~$0.01/hr
#
# DO NOT LEAVE THIS RUNNING. It is not cheaper per hour than the development
# profile in any meaningful way -- the saving comes entirely from the hours it
# does *not* run. Left up for a month it is still ~$130.
#
# WHAT IS DELIBERATELY DIFFERENT FROM A REAL ENVIRONMENT
# ------------------------------------------------------
# Every one of these would be wrong for anything holding real data. They are
# safe here only because this stack is created and destroyed within hours and
# never holds anything anyone cares about.
#
#   skip_final_snapshot          true  -> no RDS snapshot survives the destroy
#   secret_recovery_window_days  0     -> secrets vanish immediately
#   ecr_force_delete             true  -> repositories delete with images inside
#   db_deletion_protection       false -> destroy is actually permitted
#   db_backup_retention_days     1     -> the minimum AWS allows
#
# The point of putting them in a separate file, rather than changing the
# defaults, is that the safe values remain the defaults: you have to ask for
# this behaviour by name.
# =============================================================================

environment = "development"
aws_region  = "eu-west-1"
owner_team  = "platform-engineering"

# -----------------------------------------------------------------------------
# CI/CD — let GitHub Actions deploy to this cluster without a long-lived key
# -----------------------------------------------------------------------------
# Creates the OIDC provider, the deploy role, and (the part that is easy to
# forget) the EKS access entry that gives that role any Kubernetes permission at
# all. Costs nothing: IAM and access entries are free.
github_repository = "jarrasofts/good_app"

# The numeric IDs are NOT optional decoration. This repository's OIDC tokens
# carry an immutable subject claim -- repo:OWNER@<id>/REPO@<id>:environment:NAME
# -- and a trust policy written against the documented name-only form matches
# nothing, failing with an "AssumeRoleWithWebIdentity not authorized" error that
# names no cause. Rediscover them with:
#   gh api repos/jarrasofts/good_app --jq '{repo: .id, owner: .owner.id}'
github_owner_id      = "181700065"
github_repository_id = "1311908874"

# Only `staging` exists as a real target today. `production` is listed so the
# trust policy is ready, but the Deploy workflow will keep skipping it until the
# production secrets are set -- which is the honest state of affairs.
github_deploy_environments = ["staging", "production"]

# -----------------------------------------------------------------------------
# Networking — minimal but still genuinely private
# -----------------------------------------------------------------------------
vpc_cidr = "10.90.0.0/16"

# Two AZs, the minimum EKS accepts. Not highly available, and that is fine for a
# verification run -- but it does mean this configuration does NOT demonstrate
# the multi-AZ failover behaviour production relies on.
availability_zone_count = 2

# One NAT gateway. At $0.045/hr it is the second-largest line item after the
# control plane, and it cannot be removed: the nodes are in private subnets and
# need egress to pull images and reach the EKS API.
single_nat_gateway = true

# OFF. Four interface endpoints across two AZs is eight ENIs at ~$0.01/hr =
# $0.08/hr, which over a 4-hour run costs more than the NAT data processing they
# exist to avoid. This is the cost bug that made the original estimate wrong.
enable_vpc_endpoints = false

# -----------------------------------------------------------------------------
# EKS — smallest cluster that will actually schedule the workload
# -----------------------------------------------------------------------------
kubernetes_version = "1.31"

# Graviton (t4g) is the cheapest thing that runs the pods, and the images are
# built for amd64... so t3/t3a it is. Spot, because a reclaim during a 4-hour
# verification is a non-event -- and if one happens, it exercises the
# PodDisruptionBudgets for free.
node_instance_types = ["t3.small", "t3a.small", "t3.medium"]
node_capacity_type  = "SPOT"

# Two nodes: one is not enough once kube-system, the ingress controller and
# three application Deployments with anti-affinity are scheduled.
node_group_min_size     = 2
node_group_max_size     = 3
node_group_desired_size = 2

# -----------------------------------------------------------------------------
# RDS — smallest instance, no protection, no lingering artifacts
# -----------------------------------------------------------------------------
db_instance_class        = "db.t4g.micro"
db_allocated_storage     = 20
db_max_allocated_storage = 50
db_multi_az              = false
db_backup_retention_days = 1

# Destroy must actually succeed and leave nothing behind.
db_deletion_protection = false
skip_final_snapshot    = true

# NOTE ON THE CELERY WORKER (set via Helm, not here):
# `worker.concurrency` drives the CPU request, because a prefork pool costs
# roughly 60m per child plus ~40m for the parent BEFORE any task runs. On these
# t3.small nodes, concurrency 4 with the chart's default 250m request is the
# practical ceiling -- two worker replicas would otherwise not fit alongside
# the API, the frontend and kube-system.

# -----------------------------------------------------------------------------
# ElastiCache — single node
# -----------------------------------------------------------------------------
redis_node_type = "cache.t4g.micro"
# One node means no failover. Losing it would lose the cache AND the Celery
# queue -- acceptable only because nothing here is real.
redis_num_cache_nodes    = 1
redis_automatic_failover = false

# -----------------------------------------------------------------------------
# Teardown hygiene
# -----------------------------------------------------------------------------
# 0 = delete immediately. With the default 7-day window the secret NAME stays
# reserved, so a destroy/apply cycle on the same day fails with "already
# scheduled for deletion".
secret_recovery_window_days = 0

# ECR repositories will contain the images we push, and `terraform destroy`
# refuses to delete a non-empty repository without this.
ecr_force_delete = true

# 1 day: CloudWatch log groups survive the stack otherwise and keep billing.
log_retention_days         = 1
enable_deletion_protection = false
