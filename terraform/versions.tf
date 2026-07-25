# =============================================================================
# Provider and backend configuration.
#
# Two decisions worth understanding:
#
# 1. **Pinned provider versions** (`~>` = allow patch/minor, forbid major).
#    An unpinned provider means `terraform init` on a Tuesday produces a
#    different plan than the same code did on Monday. That is not
#    infrastructure-as-code, it is infrastructure-as-suggestion.
#
# 2. **Remote state with locking.** Local state cannot be shared, cannot be
#    locked, and is trivially lost. S3 + native locking gives both, and
#    versioning on the bucket gives point-in-time recovery when someone runs
#    `terraform destroy` in the wrong directory.
# =============================================================================

terraform {
  required_version = ">= 1.9.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.33"
    }
    helm = {
      source  = "hashicorp/helm"
      version = "~> 2.16"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0"
    }
  }

  # Partial backend configuration: the bucket and key are supplied at init time
  # so the same code serves every environment without a `terraform.tfstate`
  # path baked into it.
  #
  #   terraform init \
  #     -backend-config="bucket=urlshortener-tfstate" \
  #     -backend-config="key=production/terraform.tfstate" \
  #     -backend-config="region=eu-west-1"
  #
  # The bucket itself must be created out-of-band (chicken and egg) with
  # versioning ON, public access blocked, and default encryption enabled.
  backend "s3" {
    encrypt = true
    # Native S3 state locking (Terraform >= 1.9) -- no DynamoDB table needed.
    use_lockfile = true
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    # Applied to every taggable resource. This is what makes cost allocation,
    # incident ownership and "what is this and can I delete it?" answerable
    # without asking anyone.
    tags = {
      Project     = var.project_name
      Environment = var.environment
      ManagedBy   = "terraform"
      Repository  = "github.com/example-org/urlshortener"
      Owner       = var.owner_team
    }
  }
}

# The Kubernetes and Helm providers authenticate against the cluster this same
# configuration creates. `exec` fetches a short-lived token at apply time rather
# than storing a long-lived one in state -- credentials in state are readable by
# anyone with access to the state bucket.
provider "kubernetes" {
  host                   = module.eks.cluster_endpoint
  cluster_ca_certificate = base64decode(module.eks.cluster_certificate_authority_data)

  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--cluster-name", module.eks.cluster_name, "--region", var.aws_region]
  }
}

provider "helm" {
  kubernetes {
    host                   = module.eks.cluster_endpoint
    cluster_ca_certificate = base64decode(module.eks.cluster_certificate_authority_data)

    exec {
      api_version = "client.authentication.k8s.io/v1beta1"
      command     = "aws"
      args        = ["eks", "get-token", "--cluster-name", module.eks.cluster_name, "--region", var.aws_region]
    }
  }
}
