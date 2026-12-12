terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }

  # State lives in the finops account, created by aws-landing-zone/finops
  # (dashboard.tf). The pipeline role in that account is the only writer.
  backend "s3" {
    bucket       = "lz-finops-dashboard-state-499598415530"
    key          = "aws-cost-intelligence-dashboard/lz.tfstate"
    region       = "us-east-1"
    use_lockfile = true
    encrypt      = true
    kms_key_id   = "alias/lz-finops-dashboard-state"
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project     = "cost-dashboard"
      Environment = "platform"
      Owner       = "jordan"
      ManagedBy   = "terraform"
      CostCenter  = "cc-0001"
    }
  }
}

data "aws_caller_identity" "current" {}

locals {
  name       = "lz-cost-dashboard"
  account_id = data.aws_caller_identity.current.account_id
}
