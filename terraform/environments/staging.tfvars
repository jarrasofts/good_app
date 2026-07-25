# Staging environment (~$400/month).
#
# Staging is a production *rehearsal*. Everything structural matches production
# -- three AZs, HA NAT, managed services, deletion protection -- and only the
# instance sizes differ. A staging environment shaped differently from
# production validates nothing except itself.

environment = "staging"
aws_region  = "eu-west-1"
owner_team  = "platform-engineering"

vpc_cidr                = "10.20.0.0/16"
availability_zone_count = 3
# One NAT per AZ, as in production: it is the only way to rehearse an AZ
# failure honestly.
single_nat_gateway = false

kubernetes_version      = "1.31"
node_capacity_type      = "ON_DEMAND"
node_instance_types     = ["t3.large", "t3a.large"]
node_group_min_size     = 2
node_group_max_size     = 6
node_group_desired_size = 2

db_instance_class        = "db.t4g.small"
db_allocated_storage     = 50
db_max_allocated_storage = 200
# Single-AZ: staging can tolerate a failover-length outage, and Multi-AZ roughly
# doubles the RDS bill. The failover *path* is still exercised in production.
db_multi_az              = false
db_backup_retention_days = 7
db_deletion_protection   = true

redis_node_type = "cache.t4g.small"
# Two nodes so the automatic-failover path is genuinely tested before it matters.
redis_num_cache_nodes    = 2
redis_automatic_failover = true

domain_name                = "staging.sho.rt"
log_retention_days         = 30
enable_deletion_protection = true
