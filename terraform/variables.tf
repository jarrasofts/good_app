# =============================================================================
# Input variables.
#
# Every variable has a `description` and, where a wrong value would be
# expensive, a `validation` block. Validation at plan time is far cheaper than
# discovering at apply time that you asked for an instance class that does not
# exist in the region.
# =============================================================================

# -----------------------------------------------------------------------------
# Core
# -----------------------------------------------------------------------------
variable "project_name" {
  description = "Short project identifier. Used as a prefix for every resource name."
  type        = string
  default     = "urlshortener"

  validation {
    # Must be a valid DNS label component: it ends up in RDS identifiers, ALB
    # names and S3 bucket names, all of which are stricter than IAM names.
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.project_name))
    error_message = "project_name must be 2-21 lowercase alphanumeric or hyphen characters, starting with a letter."
  }
}

variable "environment" {
  description = "Deployment environment."
  type        = string

  validation {
    condition     = contains(["development", "staging", "production"], var.environment)
    error_message = "environment must be one of: development, staging, production."
  }
}

variable "owner_team" {
  description = "Team responsible for these resources. Appears in the default tags."
  type        = string
  default     = "platform-engineering"
}

variable "aws_region" {
  description = "AWS region."
  type        = string
  default     = "eu-west-1"
}

# -----------------------------------------------------------------------------
# Networking
# -----------------------------------------------------------------------------
variable "vpc_cidr" {
  description = "CIDR block for the VPC. /16 leaves room for a large node group and future subnets."
  type        = string
  default     = "10.0.0.0/16"

  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0))
    error_message = "vpc_cidr must be a valid IPv4 CIDR block."
  }
}

variable "availability_zone_count" {
  description = <<-EOT
    Number of availability zones to span.

    Three is the minimum for a genuinely highly-available deployment: with two,
    losing one AZ removes half your capacity, and an RDS Multi-AZ failover has
    nowhere to fail over to if the surviving AZ is also degraded.
  EOT
  type        = number
  default     = 3

  validation {
    condition     = var.availability_zone_count >= 2 && var.availability_zone_count <= 4
    error_message = "availability_zone_count must be between 2 and 4."
  }
}

variable "single_nat_gateway" {
  description = <<-EOT
    Use one NAT gateway for all private subnets instead of one per AZ.

    A NAT gateway costs roughly $32/month plus data processing, so one-per-AZ is
    ~$100/month. The trade-off is real: a single gateway is a single point of
    failure AND makes cross-AZ data transfer charges appear. True for
    development, false for production.
  EOT
  type        = bool
  default     = true
}

# -----------------------------------------------------------------------------
# EKS
# -----------------------------------------------------------------------------
variable "kubernetes_version" {
  description = "EKS control plane version. AWS supports each version for ~14 months."
  type        = string
  default     = "1.31"
}

variable "node_instance_types" {
  description = <<-EOT
    Instance types for the managed node group.

    A list rather than a single type on purpose: with several compatible types
    the EC2 fleet can satisfy capacity from whichever has availability, which
    dramatically reduces spot interruptions and 'InsufficientInstanceCapacity'
    failures.
  EOT
  type        = list(string)
  default     = ["t3.medium", "t3a.medium"]
}

variable "node_capacity_type" {
  description = "ON_DEMAND or SPOT. Spot is ~70% cheaper but can be reclaimed with 2 minutes' notice."
  type        = string
  default     = "ON_DEMAND"

  validation {
    condition     = contains(["ON_DEMAND", "SPOT"], var.node_capacity_type)
    error_message = "node_capacity_type must be ON_DEMAND or SPOT."
  }
}

variable "node_group_min_size" {
  description = "Minimum nodes in the managed node group."
  type        = number
  default     = 2
}

variable "node_group_max_size" {
  description = "Maximum nodes. The ceiling on what the cluster autoscaler may provision."
  type        = number
  default     = 6
}

variable "node_group_desired_size" {
  description = <<-EOT
    Initial node count.

    Only used at creation: the cluster autoscaler manages it afterwards, and
    Terraform ignores subsequent drift (see the lifecycle block in main.tf).
    Without that, every `terraform apply` would reset the cluster's scale.
  EOT
  type        = number
  default     = 2
}

variable "cluster_endpoint_public_access_cidrs" {
  description = <<-EOT
    CIDRs allowed to reach the EKS public API endpoint.

    The default 0.0.0.0/0 is the AWS default and is acceptable ONLY because EKS
    still requires IAM authentication. Restricting it to your office/VPN ranges
    removes an entire class of credential-stuffing attempts, and production
    should do exactly that.
  EOT
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

# -----------------------------------------------------------------------------
# RDS
# -----------------------------------------------------------------------------
variable "db_instance_class" {
  description = "RDS instance class. db.t4g.* (Graviton) is ~20% cheaper than the x86 equivalent."
  type        = string
  default     = "db.t4g.small"
}

variable "db_allocated_storage" {
  description = "Initial storage in GiB."
  type        = number
  default     = 20
}

variable "db_max_allocated_storage" {
  description = <<-EOT
    Ceiling for RDS storage autoscaling.

    Setting this is what prevents the classic 3am page: the click_events table
    grows monotonically, storage fills, and the database goes read-only. With
    autoscaling the volume grows on its own; the ceiling stops a runaway from
    becoming a runaway bill.
  EOT
  type        = number
  default     = 200
}

variable "db_engine_version" {
  description = <<-EOT
    PostgreSQL version.

    MAJOR VERSION ONLY ("16", not "16.4"). RDS then selects the latest
    available minor, which is what `auto_minor_version_upgrade = true` would
    move it to anyway -- so pinning a minor is false precision.

    It is also actively fragile: AWS *removes* old minors as they age out. This
    configuration originally pinned 16.4, which no longer exists in eu-west-1
    (only 16.9+ remain), and the apply failed with

        InvalidParameterCombination: Cannot find version 16.4 for postgres

    after 8 minutes of provisioning. A major-version-only value cannot rot that
    way. Pin a minor only when a specific patch is genuinely required, and
    expect to revisit it.
  EOT
  type        = string
  default     = "16"
}

variable "db_multi_az" {
  description = <<-EOT
    Provision a synchronous standby in another AZ.

    Roughly doubles the cost and is non-negotiable for production: without it,
    an AZ failure or a patching event is a full outage rather than a ~60 second
    automatic failover.
  EOT
  type        = bool
  default     = false
}

variable "db_backup_retention_days" {
  description = "Automated backup retention. 0 disables backups AND point-in-time recovery."
  type        = number
  default     = 7

  validation {
    condition     = var.db_backup_retention_days >= 1 && var.db_backup_retention_days <= 35
    error_message = "db_backup_retention_days must be between 1 and 35. Never set 0: it silently disables point-in-time recovery."
  }
}

variable "db_deletion_protection" {
  description = "Refuse `terraform destroy` on the database. Leave true in every shared environment."
  type        = bool
  default     = true
}

variable "db_name" {
  description = "Initial database name."
  type        = string
  default     = "urlshortener"
}

variable "db_username" {
  description = "Master username. The password is generated and stored in Secrets Manager, never here."
  type        = string
  default     = "urlshortener"
}

# -----------------------------------------------------------------------------
# ElastiCache
# -----------------------------------------------------------------------------
variable "redis_node_type" {
  description = "ElastiCache node type."
  type        = string
  default     = "cache.t4g.micro"
}

variable "redis_num_cache_nodes" {
  description = <<-EOT
    Number of nodes in the replication group.

    1 = no replica, so a node failure loses the cache AND the Celery broker
    queue. 2+ enables automatic failover, which is what production needs.
  EOT
  type        = number
  default     = 1
}

variable "redis_engine_version" {
  description = "Redis engine version."
  type        = string
  default     = "7.1"
}

variable "redis_automatic_failover" {
  description = "Enable automatic failover. Requires redis_num_cache_nodes >= 2."
  type        = bool
  default     = false
}

# -----------------------------------------------------------------------------
# Application
# -----------------------------------------------------------------------------
variable "domain_name" {
  description = "Public hostname for the shortener. Used for the ACM certificate and the ingress."
  type        = string
  default     = ""
}

variable "enable_deletion_protection" {
  description = "Global switch for deletion protection on stateful resources."
  type        = bool
  default     = true
}

variable "log_retention_days" {
  description = <<-EOT
    CloudWatch log retention.

    Unset means "forever", which is both a growing bill and a compliance
    liability -- you cannot honour a deletion request for data you keep
    indefinitely.
  EOT
  type        = number
  default     = 30

  validation {
    condition = contains(
      [1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1827, 3653],
      var.log_retention_days
    )
    error_message = "log_retention_days must be one of the values CloudWatch accepts."
  }
}

# -----------------------------------------------------------------------------
# Ephemeral / teardown behaviour
#
# These exist because a "deploy, verify, destroy" run has different needs from a
# long-lived environment. Every one of them defaults to the SAFE (long-lived)
# value; the ephemeral profile opts out explicitly. Getting this wrong in the
# other direction -- defaulting to convenient -- is how production databases get
# destroyed without a final snapshot.
# -----------------------------------------------------------------------------
variable "skip_final_snapshot" {
  description = <<-EOT
    Skip the RDS final snapshot on destroy.

    MUST stay false for anything holding real data: the final snapshot is the
    last line of defence against an accidental destroy. Set true only for a
    throwaway environment, where the snapshot would otherwise linger and keep
    costing storage after everything else is gone.
  EOT
  type        = bool
  default     = false
}

variable "secret_recovery_window_days" {
  description = <<-EOT
    Secrets Manager recovery window.

    0 deletes immediately. Non-zero (7-30) keeps the secret recoverable, but the
    name stays reserved for that whole period -- so a destroy/apply cycle inside
    the window fails with "already scheduled for deletion". Use 0 for ephemeral
    environments, 7+ for real ones.
  EOT
  type        = number
  default     = 7

  validation {
    condition     = var.secret_recovery_window_days == 0 || (var.secret_recovery_window_days >= 7 && var.secret_recovery_window_days <= 30)
    error_message = "secret_recovery_window_days must be 0 (immediate) or between 7 and 30."
  }
}

variable "ecr_force_delete" {
  description = <<-EOT
    Allow `terraform destroy` to delete an ECR repository that still contains
    images. Without it, destroy fails on any repository that was ever pushed to,
    which strands the repository (and its storage cost) behind a half-torn-down
    stack.
  EOT
  type        = bool
  default     = false
}

variable "enable_vpc_endpoints" {
  description = <<-EOT
    Create VPC interface endpoints for ECR, Secrets Manager and CloudWatch Logs.

    COST WARNING: interface endpoints are billed per availability zone, so four
    endpoints across three AZs is twelve ENIs at ~$0.01/hr each -- about
    $88/month before any data transfer. They earn that back only at meaningful
    image-pull volume, by avoiding NAT data-processing charges.

    For a small or short-lived environment they cost several times more than the
    NAT traffic they replace, which is why this defaults to false. Turn it on
    for a busy production cluster, not for a review environment.
  EOT
  type        = bool
  default     = false
}
