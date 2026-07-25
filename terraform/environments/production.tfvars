# Production environment (~$1,200/month).
#
# Every value here is chosen for availability and recoverability first, cost
# second. Where a setting is expensive, the comment says what it buys.

environment = "production"
aws_region  = "eu-west-1"
owner_team  = "platform-engineering"

vpc_cidr                = "10.0.0.0/16"
availability_zone_count = 3
# One NAT gateway per AZ. A shared gateway is a single point of failure for all
# egress, and it also generates cross-AZ data transfer charges that erase most
# of the saving at any real traffic level.
single_nat_gateway = false

kubernetes_version = "1.31"
# On-demand only. A spot reclamation during a traffic peak is precisely when you
# cannot afford to lose capacity.
node_capacity_type = "ON_DEMAND"
# Several compatible types so the EC2 fleet can always satisfy capacity, rather
# than failing with InsufficientInstanceCapacity in one instance family.
node_instance_types     = ["m6i.large", "m6a.large", "m5.large"]
node_group_min_size     = 3
node_group_max_size     = 20
node_group_desired_size = 4

# Restrict the EKS public API endpoint to the corporate VPN and the CI egress
# addresses. IAM still authenticates every call, but there is no reason for the
# endpoint to be reachable from the whole internet.
cluster_endpoint_public_access_cidrs = [
  "203.0.113.0/24",  # office / VPN
  "198.51.100.42/32" # CI egress NAT
]

db_instance_class    = "db.r6g.large"
db_allocated_storage = 100
# Ceiling for storage autoscaling. click_events grows monotonically; without
# autoscaling the volume eventually fills and the database goes read-only.
db_max_allocated_storage = 1000
# Non-negotiable. Without Multi-AZ, an AZ failure or a routine patch event is a
# full outage rather than a ~60 second automatic failover.
db_multi_az = true
# 30 days of point-in-time recovery. The realistic disaster is not a lost
# instance, it is a bad migration discovered three weeks later.
db_backup_retention_days = 30
db_deletion_protection   = true

redis_node_type = "cache.r7g.large"
# A replica in a second AZ. With one node, losing it loses the cache AND the
# Celery broker queue -- i.e. every in-flight click event.
redis_num_cache_nodes    = 2
redis_automatic_failover = true

domain_name                = "sho.rt"
log_retention_days         = 90
enable_deletion_protection = true
