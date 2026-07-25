# Development / review environment (~$180/month).
#
# Optimised for cost, not resilience. Everything here that differs from
# production is a deliberate, documented trade-off rather than an oversight.

environment = "development"
aws_region  = "eu-west-1"
owner_team  = "platform-engineering"

vpc_cidr                = "10.10.0.0/16"
availability_zone_count = 2
# One shared NAT gateway: saves ~$65/month, single point of failure for egress.
single_nat_gateway = true

kubernetes_version = "1.31"
# Spot instances: ~70% cheaper. Nodes can be reclaimed with 2 minutes' notice,
# which is exactly the kind of disruption a development cluster should survive
# anyway (and a good rehearsal for the PodDisruptionBudgets).
node_capacity_type      = "SPOT"
node_instance_types     = ["t3.medium", "t3a.medium", "t3.large"]
node_group_min_size     = 1
node_group_max_size     = 4
node_group_desired_size = 2

db_instance_class        = "db.t4g.micro"
db_allocated_storage     = 20
db_max_allocated_storage = 100
db_multi_az              = false
db_backup_retention_days = 1
db_deletion_protection   = false

redis_node_type          = "cache.t4g.micro"
redis_num_cache_nodes    = 1
redis_automatic_failover = false

log_retention_days         = 7
enable_deletion_protection = false
