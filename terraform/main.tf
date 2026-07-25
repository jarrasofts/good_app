# =============================================================================
# AWS infrastructure for the URL shortener.
#
#   VPC (3 AZs, public + private + database subnets)
#     EKS               -- API, worker and frontend pods
#     RDS PostgreSQL    -- the durable store, in isolated database subnets
#     ElastiCache Redis -- cache + Celery broker, in private subnets
#     Secrets Manager   -- generated credentials, never in state or in Git
#
# The community modules (terraform-aws-modules/*) are used deliberately. A
# hand-rolled EKS module is roughly 800 lines of IAM, OIDC and launch-template
# minutiae that thousands of people have already got wrong on your behalf.
#
# THE MOST IMPORTANT PROPERTY OF THIS FILE: PostgreSQL and Redis have NO public
# route and NO security-group rule from anywhere except the EKS node security
# group. They are unreachable from the internet by construction, not by policy.
# =============================================================================

locals {
  name = "${var.project_name}-${var.environment}"

  # Take the first N AZs the region actually offers. Hard-coding "eu-west-1a"
  # breaks the moment you deploy to another region -- and AZ *names* are mapped
  # differently per account, so even within a region they are not portable.
  azs = slice(data.aws_availability_zones.available.names, 0, var.availability_zone_count)

  # /24s carved out of the VPC CIDR.
  #   public   -- NAT gateways and the load balancer
  #   private  -- EKS nodes and ElastiCache
  #   database -- RDS only, with no NAT route at all
  public_subnets   = [for index in range(var.availability_zone_count) : cidrsubnet(var.vpc_cidr, 8, index)]
  private_subnets  = [for index in range(var.availability_zone_count) : cidrsubnet(var.vpc_cidr, 8, index + 10)]
  database_subnets = [for index in range(var.availability_zone_count) : cidrsubnet(var.vpc_cidr, 8, index + 20)]

  is_production = var.environment == "production"

  tags = {
    Name = local.name
  }
}

data "aws_availability_zones" "available" {
  state = "available"

  filter {
    # Local Zones and Wavelength zones do not support EKS, RDS or ElastiCache.
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

data "aws_caller_identity" "current" {}

# =============================================================================
# Networking
# =============================================================================
module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 5.13"

  name = local.name
  cidr = var.vpc_cidr
  azs  = local.azs

  public_subnets   = local.public_subnets
  private_subnets  = local.private_subnets
  database_subnets = local.database_subnets

  # A dedicated subnet group and route table for the database tier: RDS gets no
  # route to a NAT gateway, so it cannot reach the internet even if something
  # inside it tries.
  create_database_subnet_group       = true
  create_database_subnet_route_table = true

  enable_nat_gateway = true
  single_nat_gateway = var.single_nat_gateway
  # One NAT per AZ in production: a NAT gateway failure otherwise takes out
  # egress for every private subnet at once.
  one_nat_gateway_per_az = !var.single_nat_gateway

  enable_dns_hostnames = true
  enable_dns_support   = true

  # VPC flow logs to CloudWatch. The first thing an incident responder asks for
  # and the thing nobody enables until after the incident.
  enable_flow_log                                 = true
  create_flow_log_cloudwatch_log_group            = true
  create_flow_log_cloudwatch_iam_role             = true
  flow_log_max_aggregation_interval               = 60
  flow_log_cloudwatch_log_group_retention_in_days = var.log_retention_days

  # Tags the AWS Load Balancer Controller looks for when deciding which subnets
  # to place an ALB/NLB in. Without them, ingress creation fails with an
  # unhelpful "could not find any suitable subnets".
  public_subnet_tags = {
    "kubernetes.io/role/elb"              = "1"
    "kubernetes.io/cluster/${local.name}" = "shared"
  }
  private_subnet_tags = {
    "kubernetes.io/role/internal-elb"     = "1"
    "kubernetes.io/cluster/${local.name}" = "shared"
    # Tells the cluster autoscaler these subnets are fair game.
    "karpenter.sh/discovery" = local.name
  }

  tags = local.tags
}

# VPC endpoints keep traffic to AWS services on the AWS backbone instead of
# routing it out through the NAT gateway. Two wins: no NAT data-processing
# charges for ECR image pulls (which are large and frequent), and the traffic
# never touches the public internet.
module "vpc_endpoints" {
  source  = "terraform-aws-modules/vpc/aws//modules/vpc-endpoints"
  version = "~> 5.13"

  # OPT-IN, and the default is off. Interface endpoints bill per availability
  # zone: four endpoints across three AZs is twelve ENIs at ~$0.01/hr, about
  # $88/month before any data transfer. They only earn that back at meaningful
  # image-pull volume; below that they cost several times the NAT charges they
  # were added to avoid. See `enable_vpc_endpoints` in variables.tf.
  count = var.enable_vpc_endpoints ? 1 : 0

  vpc_id = module.vpc.vpc_id

  endpoints = {
    # Gateway endpoint: free, and S3 is where ECR stores the actual layers.
    s3 = {
      service         = "s3"
      service_type    = "Gateway"
      route_table_ids = concat(module.vpc.private_route_table_ids, module.vpc.database_route_table_ids)
      tags            = { Name = "${local.name}-s3" }
    }
    ecr_api = {
      service             = "ecr.api"
      private_dns_enabled = true
      subnet_ids          = module.vpc.private_subnets
      security_group_ids  = [aws_security_group.vpc_endpoints[0].id]
    }
    ecr_dkr = {
      service             = "ecr.dkr"
      private_dns_enabled = true
      subnet_ids          = module.vpc.private_subnets
      security_group_ids  = [aws_security_group.vpc_endpoints[0].id]
    }
    # So pods can read their secrets without egressing through NAT.
    secretsmanager = {
      service             = "secretsmanager"
      private_dns_enabled = true
      subnet_ids          = module.vpc.private_subnets
      security_group_ids  = [aws_security_group.vpc_endpoints[0].id]
    }
    logs = {
      service             = "logs"
      private_dns_enabled = true
      subnet_ids          = module.vpc.private_subnets
      security_group_ids  = [aws_security_group.vpc_endpoints[0].id]
    }
  }

  tags = local.tags
}

resource "aws_security_group" "vpc_endpoints" {
  count = var.enable_vpc_endpoints ? 1 : 0

  name_prefix = "${local.name}-vpce-"
  description = "Allow HTTPS from inside the VPC to the interface endpoints"
  vpc_id      = module.vpc.vpc_id

  ingress {
    description = "HTTPS from within the VPC"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }

  tags = merge(local.tags, { Name = "${local.name}-vpce" })

  lifecycle {
    # A security group cannot be deleted while an ENI still references it, so
    # replacements must create the new one first.
    create_before_destroy = true
  }
}

# =============================================================================
# EKS
# =============================================================================
module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 20.26"

  cluster_name    = local.name
  cluster_version = var.kubernetes_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  # Public endpoint for kubectl and CI; private endpoint so in-VPC traffic never
  # leaves the network. IAM authentication applies either way, but restricting
  # `cluster_endpoint_public_access_cidrs` in production is still worth doing.
  cluster_endpoint_public_access       = true
  cluster_endpoint_private_access      = true
  cluster_endpoint_public_access_cidrs = var.cluster_endpoint_public_access_cidrs

  # Control-plane logs to CloudWatch. `audit` in particular is the only way to
  # answer "who deleted that deployment?" after the fact.
  cluster_enabled_log_types              = ["api", "audit", "authenticator", "controllerManager", "scheduler"]
  cloudwatch_log_group_retention_in_days = var.log_retention_days

  # Envelope-encrypt Kubernetes Secrets in etcd with a customer-managed KMS key.
  # Without this, Secrets are only base64-encoded at rest.
  create_kms_key                  = true
  cluster_encryption_config       = { resources = ["secrets"] }
  kms_key_deletion_window_in_days = 7

  # The IAM-to-Kubernetes bridge. `API` mode uses EKS access entries instead of
  # the legacy aws-auth ConfigMap, which was famously easy to lock yourself out
  # of with a bad edit.
  authentication_mode                      = "API_AND_CONFIG_MAP"
  enable_cluster_creator_admin_permissions = true

  cluster_addons = {
    coredns    = { most_recent = true }
    kube-proxy = { most_recent = true }
    vpc-cni = {
      most_recent    = true
      before_compute = true # must exist before nodes join, or they never get IPs
      configuration_values = jsonencode({
        env = {
          # Prefix delegation multiplies the number of pods per node by
          # allocating /28 blocks instead of individual IPs -- otherwise a
          # t3.medium caps out at 17 pods.
          ENABLE_PREFIX_DELEGATION = "true"
          WARM_PREFIX_TARGET       = "1"
        }
        # NOTE: `ENABLE_NETWORK_POLICY` does NOT belong here and was rejected:
        #
        #   InvalidParameterException: ConfigurationValue provided in request is
        #   not supported: [$.env.ENABLE_NETWORK_POLICY: is not defined in the
        #   schema and the schema does not allow additional properties]
        #
        # The addon validates configuration_values against a published JSON
        # schema, so an unrecognised key is a hard failure rather than a warning.
        # Inspect what a given addon version accepts with:
        #
        #   aws eks describe-addon-configuration \
        #     --addon-name vpc-cni --addon-version <v> --query configurationSchema
        #
        # NetworkPolicy enforcement is therefore NOT enabled on this cluster.
        # That is acceptable here because the chart ships `networkPolicy.enabled:
        # false` by default and the ephemeral profile does not turn it on -- but
        # it means any NetworkPolicy applied to this cluster would be accepted by
        # the API server and silently not enforced, which is worse than an error.
        # Before relying on NetworkPolicy, confirm the CNI actually enforces it.
      })
    }
    aws-ebs-csi-driver = {
      most_recent              = true
      service_account_role_arn = module.ebs_csi_irsa.iam_role_arn
    }

    # WITHOUT THIS, EVERY HorizontalPodAutoscaler IS DECORATION.
    #
    # EKS does not install metrics-server, and nothing warns you: the HPA
    # objects are created happily and simply report `<unknown>` for every
    # target forever. So the cluster looks autoscaled, `kubectl get hpa`
    # returns rows, and the replica count never moves -- including during the
    # traffic spike the autoscaling existed for.
    #
    # Found by verifying a live deployment, not by any plan or lint: nothing in
    # the Helm chart or the Terraform expresses the dependency between an HPA
    # and the metrics API that feeds it.
    metrics-server = {
      most_recent = true
    }
  }

  eks_managed_node_group_defaults = {
    # Bottlerocket: a minimal, immutable, container-purpose OS. No package
    # manager and no shell in the host container means dramatically less to
    # patch and to attack.
    ami_type       = "BOTTLEROCKET_x86_64"
    instance_types = var.node_instance_types

    # RAISE THE POD-PER-NODE CEILING TO MATCH PREFIX DELEGATION.
    #
    # `ENABLE_PREFIX_DELEGATION=true` on the vpc-cni addon (above) lifts the
    # *IP address* limit -- but kubelet's `--max-pods` is computed from the
    # instance type at BOOTSTRAP and is not affected by it. Enabling prefix
    # delegation without also raising max-pods therefore does nothing at all.
    #
    # Observed on this cluster: t3.small nodes reported `allocatable.pods: 8`.
    # With kube-system, ingress-nginx and the application, two nodes were
    # completely full at 16 pods, and adding metrics-server left a backend
    # replica and the migration Job Pending with
    #
    #     0/2 nodes are available: 2 Too many pods
    #
    # -- which reads like a resource shortage but is nothing of the kind: CPU
    # was at 26% and memory at 60%.
    #
    # With the ceiling raised, the scheduler is bounded by the CPU and memory
    # requests instead, which is what those requests are for.
    bootstrap_extra_args = <<-TOML
      [settings.kubernetes]
      max-pods = 110
    TOML

    # IMDSv2 required. IMDSv1 is the mechanism behind most cloud SSRF-to-IAM
    # escalations; hop limit 1 stops a container from reaching it at all.
    metadata_options = {
      http_endpoint               = "enabled"
      http_tokens                 = "required"
      http_put_response_hop_limit = 1
    }

    block_device_mappings = {
      xvda = {
        device_name = "/dev/xvda"
        ebs = {
          volume_size           = 50
          volume_type           = "gp3"
          encrypted             = true
          delete_on_termination = true
        }
      }
    }
  }

  eks_managed_node_groups = {
    general = {
      name           = "${local.name}-general"
      capacity_type  = var.node_capacity_type
      instance_types = var.node_instance_types

      # An IAM role name_prefix is limited to 38 characters, and the module
      # derives this one as "<node-group-name>-eks-node-group-". With the node
      # group named after the cluster that is
      #
      #   urlshortener-development-general-eks-node-group-   = 48 chars
      #
      # which fails at plan time with a message that names the module's internal
      # resource rather than anything in this file. Setting it explicitly keeps
      # the node group name descriptive in the console while holding the role
      # name well inside the limit:
      #
      #   urlshortener-development-ng-                       = 28 chars
      #
      # Anything deriving an IAM name from `local.name` needs this treatment
      # once project_name + environment exceeds roughly 20 characters.
      iam_role_name = "${var.project_name}-${var.environment}-ng"

      min_size     = var.node_group_min_size
      max_size     = var.node_group_max_size
      desired_size = var.node_group_desired_size

      labels = {
        role = "general"
      }

      # Nodes must be replaced, never updated in place.
      update_config = {
        max_unavailable_percentage = 33
      }

      tags = {
        # Lets the cluster autoscaler discover and scale this group.
        "k8s.io/cluster-autoscaler/enabled"       = "true"
        "k8s.io/cluster-autoscaler/${local.name}" = "owned"
      }
    }
  }

  # The node security group needs to reach the RDS and Redis security groups;
  # those rules live on the *database* side (see below) so the dependency
  # direction stays one-way and readable.
  node_security_group_additional_rules = {
    # Required for webhooks (cert-manager, the AWS LB controller) which the
    # control plane calls back into on arbitrary ports.
    ingress_cluster_all = {
      description                   = "Control plane to node, all ports (webhooks)"
      protocol                      = "-1"
      from_port                     = 0
      to_port                       = 0
      type                          = "ingress"
      source_cluster_security_group = true
    }
  }

  tags = local.tags
}

# IRSA role for the EBS CSI driver: lets the driver create volumes using a
# scoped IAM role attached to its ServiceAccount, rather than granting the
# permission to every pod on the node.
module "ebs_csi_irsa" {
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts-eks"
  version = "~> 5.47"

  role_name             = "${local.name}-ebs-csi"
  attach_ebs_csi_policy = true

  oidc_providers = {
    main = {
      provider_arn               = module.eks.oidc_provider_arn
      namespace_service_accounts = ["kube-system:ebs-csi-controller-sa"]
    }
  }

  tags = local.tags
}

# IRSA role for the application: read-only access to exactly its own secret.
# Scoped to one resource ARN -- "secretsmanager:*" on "*" is how one compromised
# pod becomes a whole-account compromise.
module "app_irsa" {
  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts-eks"
  version = "~> 5.47"

  role_name = "${local.name}-app"

  role_policy_arns = {
    secrets = aws_iam_policy.app_secrets_read.arn
  }

  oidc_providers = {
    main = {
      provider_arn = module.eks.oidc_provider_arn
      namespace_service_accounts = [
        "${var.project_name}:${var.project_name}",
        "${var.project_name}-${var.environment}:${var.project_name}",
      ]
    }
  }

  tags = local.tags
}

resource "aws_iam_policy" "app_secrets_read" {
  name_prefix = "${local.name}-secrets-read-"
  description = "Read the application's own secrets, and nothing else"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "secretsmanager:GetSecretValue",
          "secretsmanager:DescribeSecret",
        ]
        # Explicitly enumerated. No wildcards.
        Resource = [
          aws_secretsmanager_secret.app.arn,
          aws_secretsmanager_secret.database.arn,
        ]
      },
    ]
  })

  tags = local.tags
}

# =============================================================================
# RDS PostgreSQL
# =============================================================================
resource "aws_security_group" "database" {
  name_prefix = "${local.name}-db-"
  description = "PostgreSQL access from the EKS nodes only"
  vpc_id      = module.vpc.vpc_id

  # NO egress rules and NO ingress from the internet. The only way in is the
  # rule below, from the node security group.
  tags = merge(local.tags, { Name = "${local.name}-db" })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_vpc_security_group_ingress_rule" "database_from_nodes" {
  security_group_id = aws_security_group.database.id
  description       = "PostgreSQL from EKS nodes"

  # Referencing the source security group rather than a CIDR means the rule
  # keeps working as node IPs change, and stops being valid the moment an
  # instance leaves the group.
  referenced_security_group_id = module.eks.node_security_group_id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"

  tags = local.tags
}

# Generated, never typed by a human and never committed. `special = true` with
# an explicit override_special because RDS rejects '/', '@', '"' and ' '.
resource "random_password" "database" {
  length           = 48
  special          = true
  override_special = "!#$%&*()-_=+[]{}<>:?"
}

resource "aws_secretsmanager_secret" "database" {
  name_prefix = "${local.name}/database-"
  description = "RDS master credentials for ${local.name}"
  # Defaults to 7 days rather than AWS's 30: long enough to recover a mistake,
  # short enough that a name can be reused during an incident. An ephemeral
  # environment sets 0, because a scheduled-for-deletion secret keeps its name
  # reserved and a destroy/apply cycle inside the window fails outright.
  recovery_window_in_days = var.secret_recovery_window_days

  tags = local.tags
}

resource "aws_secretsmanager_secret_version" "database" {
  secret_id = aws_secretsmanager_secret.database.id
  secret_string = jsonencode({
    username = var.db_username
    password = random_password.database.result
    engine   = "postgres"
    host     = aws_db_instance.main.address
    port     = aws_db_instance.main.port
    dbname   = var.db_name
    # The exact DSN the application expects, assembled once here so nothing
    # downstream has to build it (and get the driver prefix wrong).
    database_url = "postgresql+asyncpg://${var.db_username}:${urlencode(random_password.database.result)}@${aws_db_instance.main.address}:${aws_db_instance.main.port}/${var.db_name}"
  })
}

resource "aws_db_parameter_group" "main" {
  name_prefix = "${local.name}-pg16-"
  family      = "postgres16"
  description = "Tuned parameters for ${local.name}"

  # Log any statement slower than 200ms. The cheapest possible always-on
  # detector for an N+1 or a missing index.
  parameter {
    name  = "log_min_duration_statement"
    value = "200"
  }

  # Force TLS. Without this, a misconfigured client silently connects in
  # plaintext across the VPC.
  parameter {
    name         = "rds.force_ssl"
    value        = "1"
    apply_method = "pending-reboot"
  }

  parameter {
    name  = "log_connections"
    value = "1"
  }

  parameter {
    name  = "log_disconnections"
    value = "1"
  }

  # Records query statistics -- the single most useful extension for finding
  # out what is actually slow.
  parameter {
    name         = "shared_preload_libraries"
    value        = "pg_stat_statements"
    apply_method = "pending-reboot"
  }

  lifecycle {
    create_before_destroy = true
  }

  tags = local.tags
}

resource "aws_db_instance" "main" {
  identifier = local.name

  engine         = "postgres"
  engine_version = var.db_engine_version
  instance_class = var.db_instance_class

  allocated_storage = var.db_allocated_storage
  # Storage autoscaling. Without it, the monotonically growing click_events
  # table eventually fills the volume and the database goes read-only.
  max_allocated_storage = var.db_max_allocated_storage
  storage_type          = "gp3"
  storage_encrypted     = true

  db_name  = var.db_name
  username = var.db_username
  password = random_password.database.result
  port     = 5432

  # Database subnets: no route to a NAT gateway, no route to an internet
  # gateway. Combined with `publicly_accessible = false` the instance simply has
  # no path to or from the internet.
  db_subnet_group_name   = module.vpc.database_subnet_group_name
  vpc_security_group_ids = [aws_security_group.database.id]
  publicly_accessible    = false
  multi_az               = var.db_multi_az

  parameter_group_name = aws_db_parameter_group.main.name

  backup_retention_period = var.db_backup_retention_days
  # UTC windows placed in the quietest hours for a European audience, with the
  # maintenance window *after* the backup window so a failed patch has a fresh
  # snapshot to restore from.
  backup_window         = "02:00-03:00"
  maintenance_window    = "sun:03:30-sun:04:30"
  copy_tags_to_snapshot = true

  # Minor versions are applied automatically during the maintenance window;
  # major versions never are, because they can break the application.
  auto_minor_version_upgrade  = true
  allow_major_version_upgrade = false
  apply_immediately           = !local.is_production

  deletion_protection = var.db_deletion_protection && var.enable_deletion_protection
  # A final snapshot is the difference between a recoverable mistake and a
  # resume-generating event, so this defaults to taking one. An ephemeral
  # environment opts out explicitly -- otherwise the snapshot outlives the
  # `terraform destroy` and quietly keeps billing for storage.
  skip_final_snapshot       = var.skip_final_snapshot
  final_snapshot_identifier = var.skip_final_snapshot ? null : "${local.name}-final-${formatdate("YYYYMMDDhhmmss", timestamp())}"

  performance_insights_enabled          = true
  performance_insights_retention_period = 7
  monitoring_interval                   = 60
  monitoring_role_arn                   = aws_iam_role.rds_monitoring.arn
  enabled_cloudwatch_logs_exports       = ["postgresql", "upgrade"]

  lifecycle {
    ignore_changes = [
      # Recomputed on every plan (it contains a timestamp), which would
      # otherwise show a spurious diff forever.
      final_snapshot_identifier,
      # The password is rotated in Secrets Manager, not by Terraform.
      password,
    ]
  }

  tags = merge(local.tags, { Name = local.name })
}

resource "aws_iam_role" "rds_monitoring" {
  name_prefix = "${local.name}-rds-mon-"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "monitoring.rds.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })

  tags = local.tags
}

resource "aws_iam_role_policy_attachment" "rds_monitoring" {
  role       = aws_iam_role.rds_monitoring.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"
}

# =============================================================================
# ElastiCache Redis
# =============================================================================
resource "aws_security_group" "redis" {
  name_prefix = "${local.name}-redis-"
  description = "Redis access from the EKS nodes only"
  vpc_id      = module.vpc.vpc_id

  tags = merge(local.tags, { Name = "${local.name}-redis" })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_vpc_security_group_ingress_rule" "redis_from_nodes" {
  security_group_id            = aws_security_group.redis.id
  description                  = "Redis from EKS nodes"
  referenced_security_group_id = module.eks.node_security_group_id
  from_port                    = 6379
  to_port                      = 6379
  ip_protocol                  = "tcp"

  tags = local.tags
}

resource "aws_elasticache_subnet_group" "main" {
  name       = local.name
  subnet_ids = module.vpc.private_subnets

  tags = local.tags
}

resource "aws_elasticache_parameter_group" "main" {
  # `name`, not `name_prefix`: unlike most AWS resources, this one does not
  # support a prefix. A fixed name also means `create_before_destroy` is not
  # possible here (the replacement would collide with the original), which is
  # why this resource has no lifecycle block.
  name        = "${local.name}-redis7"
  family      = "redis7"
  description = "Parameters for ${local.name}"

  # THE important setting. Redis holds the cache (db 0), the Celery broker
  # (db 1) and results (db 2). `allkeys-lru` would evict queued click events
  # under memory pressure -- silent, unlogged analytics loss. `volatile-lru`
  # only evicts keys that carry a TTL, i.e. cache entries and rate-limit
  # windows, never broker lists.
  parameter {
    name  = "maxmemory-policy"
    value = "volatile-lru"
  }

  tags = local.tags
}

resource "random_password" "redis_auth" {
  length  = 64
  special = false # ElastiCache AUTH tokens allow a restricted character set
}

resource "aws_elasticache_replication_group" "main" {
  replication_group_id = local.name
  description          = "Cache and Celery broker for ${local.name}"

  engine         = "redis"
  engine_version = var.redis_engine_version
  node_type      = var.redis_node_type
  port           = 6379

  num_cache_clusters         = var.redis_num_cache_nodes
  automatic_failover_enabled = var.redis_automatic_failover && var.redis_num_cache_nodes > 1
  multi_az_enabled           = var.redis_automatic_failover && var.redis_num_cache_nodes > 1

  subnet_group_name    = aws_elasticache_subnet_group.main.name
  security_group_ids   = [aws_security_group.redis.id]
  parameter_group_name = aws_elasticache_parameter_group.main.name

  at_rest_encryption_enabled = true
  transit_encryption_enabled = true
  auth_token                 = random_password.redis_auth.result
  # Lets the auth token be rotated without a disruptive replacement.
  auth_token_update_strategy = "ROTATE"

  # Daily snapshots. The cache itself is disposable, but the Celery broker
  # queue in db 1 is not -- losing it loses in-flight click events.
  snapshot_retention_limit = local.is_production ? 5 : 1
  snapshot_window          = "01:00-02:00"
  maintenance_window       = "sun:04:30-sun:05:30"

  auto_minor_version_upgrade = true
  apply_immediately          = !local.is_production

  log_delivery_configuration {
    destination      = aws_cloudwatch_log_group.redis_slow.name
    destination_type = "cloudwatch-logs"
    log_format       = "json"
    log_type         = "slow-log"
  }

  tags = merge(local.tags, { Name = local.name })
}

resource "aws_cloudwatch_log_group" "redis_slow" {
  name              = "/aws/elasticache/${local.name}/slow-log"
  retention_in_days = var.log_retention_days

  tags = local.tags
}

# =============================================================================
# Application secrets
# =============================================================================
resource "random_password" "admin_api_key" {
  length  = 48
  special = false # travels in an HTTP header; alphanumeric avoids escaping bugs
}

resource "random_password" "ip_hash_salt" {
  length  = 32
  special = false
}

resource "aws_secretsmanager_secret" "app" {
  name_prefix             = "${local.name}/app-"
  description             = "Application secrets for ${local.name}"
  recovery_window_in_days = var.secret_recovery_window_days

  tags = local.tags
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({
    ADMIN_API_KEY = random_password.admin_api_key.result
    IP_HASH_SALT  = random_password.ip_hash_salt.result
    # `rediss://` -- TLS in transit is enabled on the replication group above,
    # and a plain `redis://` URL would simply fail to connect.
    REDIS_URL             = "rediss://:${urlencode(random_password.redis_auth.result)}@${aws_elasticache_replication_group.main.primary_endpoint_address}:6379/0"
    CELERY_BROKER_URL     = "rediss://:${urlencode(random_password.redis_auth.result)}@${aws_elasticache_replication_group.main.primary_endpoint_address}:6379/1"
    CELERY_RESULT_BACKEND = "rediss://:${urlencode(random_password.redis_auth.result)}@${aws_elasticache_replication_group.main.primary_endpoint_address}:6379/2"
    DATABASE_URL          = "postgresql+asyncpg://${var.db_username}:${urlencode(random_password.database.result)}@${aws_db_instance.main.address}:${aws_db_instance.main.port}/${var.db_name}"
  })
}

# =============================================================================
# Container registry
# =============================================================================
resource "aws_ecr_repository" "backend" {
  name = "${var.project_name}-backend"

  # Immutable tags: pushing over an existing tag is rejected. This is what makes
  # "roll back to the previous tag" a meaningful instruction.
  image_tag_mutability = "IMMUTABLE"

  # Without this, `terraform destroy` fails on any repository that has ever been
  # pushed to -- stranding the repository, its images and their storage cost
  # behind a half-destroyed stack.
  force_delete = var.ecr_force_delete

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }

  tags = local.tags
}

resource "aws_ecr_repository" "frontend" {
  name                 = "${var.project_name}-frontend"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = var.ecr_force_delete

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }

  tags = local.tags
}

# Untagged layers accumulate quickly and are billed by the GiB.
resource "aws_ecr_lifecycle_policy" "backend" {
  repository = aws_ecr_repository.backend.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep the last 30 tagged images"
        selection = {
          tagStatus     = "tagged"
          tagPrefixList = ["v", "sha-", "main-"]
          countType     = "imageCountMoreThan"
          countNumber   = 30
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Expire untagged images after 7 days"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 7
        }
        action = { type = "expire" }
      },
    ]
  })
}

resource "aws_ecr_lifecycle_policy" "frontend" {
  repository = aws_ecr_repository.frontend.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep the last 30 tagged images"
        selection = {
          tagStatus     = "tagged"
          tagPrefixList = ["v", "sha-", "main-"]
          countType     = "imageCountMoreThan"
          countNumber   = 30
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Expire untagged images after 7 days"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 7
        }
        action = { type = "expire" }
      },
    ]
  })
}
