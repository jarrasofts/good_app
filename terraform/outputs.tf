# =============================================================================
# Outputs.
#
# Rule applied throughout: an output is either non-sensitive and useful in CI,
# or it is `sensitive = true`. Secrets are exposed as *ARNs* rather than values
# -- the consumer (External Secrets Operator, or a human with the right IAM
# role) fetches the value from Secrets Manager. Putting a password in an output
# writes it to the state file in plaintext and prints it to every CI log that
# runs `terraform output`.
# =============================================================================

# -----------------------------------------------------------------------------
# Networking
# -----------------------------------------------------------------------------
output "vpc_id" {
  description = "VPC identifier."
  value       = module.vpc.vpc_id
}

output "vpc_cidr" {
  description = "VPC CIDR block. Use it for the Helm chart's networkPolicy.allowedEgressCIDRs."
  value       = module.vpc.vpc_cidr_block
}

output "private_subnet_ids" {
  description = "Private subnet IDs (EKS nodes, ElastiCache)."
  value       = module.vpc.private_subnets
}

output "database_subnet_ids" {
  description = "Database subnet IDs. These have no route to a NAT or internet gateway."
  value       = module.vpc.database_subnets
}

# -----------------------------------------------------------------------------
# EKS
# -----------------------------------------------------------------------------
output "cluster_name" {
  description = "EKS cluster name."
  value       = module.eks.cluster_name
}

output "cluster_endpoint" {
  description = "EKS API server endpoint."
  value       = module.eks.cluster_endpoint
}

output "cluster_certificate_authority_data" {
  description = "Base64 CA certificate for the cluster."
  value       = module.eks.cluster_certificate_authority_data
  # Not secret (it is a public certificate), but it is 1.5KB of base64 that
  # would otherwise flood every `terraform output` call.
  sensitive = true
}

output "cluster_oidc_issuer_url" {
  description = "OIDC issuer URL, required to create additional IRSA roles."
  value       = module.eks.cluster_oidc_issuer_url
}

output "configure_kubectl" {
  description = "Command to configure kubectl for this cluster."
  value       = "aws eks update-kubeconfig --region ${var.aws_region} --name ${module.eks.cluster_name}"
}

output "app_irsa_role_arn" {
  description = "IAM role ARN for the application ServiceAccount. Set serviceAccount.annotations in Helm."
  value       = module.app_irsa.iam_role_arn
}

# -----------------------------------------------------------------------------
# Database
# -----------------------------------------------------------------------------
output "database_endpoint" {
  description = "RDS endpoint hostname. Set postgresql.external.host in the Helm values."
  value       = aws_db_instance.main.address
}

output "database_port" {
  description = "RDS port."
  value       = aws_db_instance.main.port
}

output "database_name" {
  description = "Initial database name."
  value       = aws_db_instance.main.db_name
}

output "database_secret_arn" {
  description = <<-EOT
    Secrets Manager ARN holding the database credentials and the assembled
    DATABASE_URL. Reference it from an ExternalSecret; never copy the value out.
  EOT
  value       = aws_secretsmanager_secret.database.arn
}

# -----------------------------------------------------------------------------
# Cache
# -----------------------------------------------------------------------------
output "redis_endpoint" {
  description = "ElastiCache primary endpoint. Set redis.external.host in the Helm values."
  value       = aws_elasticache_replication_group.main.primary_endpoint_address
}

output "redis_port" {
  description = "ElastiCache port."
  value       = aws_elasticache_replication_group.main.port
}

output "redis_tls_enabled" {
  description = "Transit encryption is on, so connection URLs must use rediss:// not redis://."
  value       = aws_elasticache_replication_group.main.transit_encryption_enabled
}

# -----------------------------------------------------------------------------
# Application secrets
# -----------------------------------------------------------------------------
output "app_secret_arn" {
  description = <<-EOT
    Secrets Manager ARN holding ADMIN_API_KEY, IP_HASH_SALT and the fully
    assembled DATABASE_URL / REDIS_URL / Celery URLs.

    Wire it into the cluster with an ExternalSecret, then point the Helm chart at
    the resulting Kubernetes Secret:

      --set secrets.create=false
      --set secrets.existingSecret=urlshortener-production-secrets

    Read the value manually (for a break-glass check only) with:

      aws secretsmanager get-secret-value --secret-id <arn> --query SecretString --output text
  EOT
  value       = aws_secretsmanager_secret.app.arn
}

# -----------------------------------------------------------------------------
# Registry
# -----------------------------------------------------------------------------
output "ecr_backend_repository_url" {
  description = "ECR repository URL for the backend image."
  value       = aws_ecr_repository.backend.repository_url
}

output "ecr_frontend_repository_url" {
  description = "ECR repository URL for the frontend image."
  value       = aws_ecr_repository.frontend.repository_url
}

# -----------------------------------------------------------------------------
# Ready-to-use Helm arguments
# -----------------------------------------------------------------------------
output "helm_values_overrides" {
  description = <<-EOT
    The `--set` flags that connect the Helm chart to this infrastructure.
    Emitted as a single string so a deploy job can consume it directly instead
    of a human transcribing endpoints by hand -- which is how staging ends up
    pointed at the production database.
  EOT
  value = join(" ", [
    "--set postgresql.enabled=false",
    "--set postgresql.external.host=${aws_db_instance.main.address}",
    "--set postgresql.external.port=${aws_db_instance.main.port}",
    "--set postgresql.external.database=${aws_db_instance.main.db_name}",
    "--set postgresql.external.username=${var.db_username}",
    "--set redis.enabled=false",
    "--set redis.external.host=${aws_elasticache_replication_group.main.primary_endpoint_address}",
    "--set redis.external.port=${aws_elasticache_replication_group.main.port}",
    "--set secrets.create=false",
    "--set secrets.existingSecret=${var.project_name}-${var.environment}-secrets",
    "--set serviceAccount.annotations.\"eks\\.amazonaws\\.com/role-arn\"=${module.app_irsa.iam_role_arn}",
  ])
}

output "deployment_summary" {
  description = "Human-readable summary of what was provisioned."
  value       = <<-EOT
    ============================================================
     ${var.project_name} — ${var.environment}
    ============================================================
     Region .............. ${var.aws_region}
     VPC ................. ${module.vpc.vpc_id} (${var.vpc_cidr})
     Availability zones .. ${join(", ", local.azs)}
     NAT gateways ........ ${var.single_nat_gateway ? "1 (shared — not HA)" : "${var.availability_zone_count} (one per AZ)"}

     EKS ................. ${module.eks.cluster_name} (v${var.kubernetes_version})
     Nodes ............... ${var.node_group_min_size}–${var.node_group_max_size} × ${join("/", var.node_instance_types)} (${var.node_capacity_type})

     PostgreSQL .......... ${var.db_instance_class}${var.db_multi_az ? " Multi-AZ" : " single-AZ"}
                           backups: ${var.db_backup_retention_days} days
     Redis ............... ${var.redis_node_type} × ${var.redis_num_cache_nodes}
                           failover: ${var.redis_automatic_failover ? "enabled" : "DISABLED"}

     Next steps:
       1. ${"aws eks update-kubeconfig --region ${var.aws_region} --name ${module.eks.cluster_name}"}
       2. Install External Secrets Operator and point it at ${aws_secretsmanager_secret.app.name}
       3. helm upgrade --install ... $(terraform output -raw helm_values_overrides)
       4. scripts/smoke-test.sh https://${var.domain_name != "" ? var.domain_name : "<ingress-host>"}
    ============================================================
  EOT
}
