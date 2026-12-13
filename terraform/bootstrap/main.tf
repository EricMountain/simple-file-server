# Chicken-and-egg: the S3 backend needs a bucket that Terraform hasn't created yet.
# This root module runs once with local state, creates the state bucket, and is then
# left alone. Its state lives in private/ (deployment-specific), via `make bootstrap`.

terraform {
  required_version = ">= 1.17"

  backend "local" {
    path = "../../private/bootstrap.tfstate"
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }
}

provider "aws" {
  region  = var.aws_region
  profile = var.aws_profile
}

variable "aws_region" {
  description = "Null: taken from AWS_REGION (exported by private/config.mk)."
  type        = string
  default     = null
}

variable "aws_profile" {
  description = "Leave null and set AWS_PROFILE in the environment instead."
  type        = string
  default     = null
}

variable "site_id" {
  description = <<-EOT
    Short name for this site, part of every resource name, so several sites can
    share an AWS account without sharing any resource. Normally exported as
    TF_VAR_site_id by private/config.mk. Changing it later replaces everything.
  EOT
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,18}[a-z0-9])?$", var.site_id))
    error_message = "1-20 characters: lowercase letters, digits and inner hyphens (bucket names are capped at 63)."
  }
}

variable "app_name" {
  description = "First part of the bucket name; short because of S3's 63-character limit."
  type        = string
  default     = "sfs"
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  state_bucket = "${var.app_name}-${var.site_id}-tfstate-${data.aws_caller_identity.current.account_id}-${data.aws_region.current.region}-an"
}

# Account-regional namespace: the name ends in -<account>-<region>-an, and no
# other AWS account can ever create it, so it can't be squatted before we create
# it nor re-registered by someone else if it's ever deleted.
resource "aws_s3_bucket" "tfstate" {
  bucket           = local.state_bucket
  bucket_namespace = "account-regional"

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = length(local.state_bucket) <= 63
      error_message = "Bucket name ${local.state_bucket} exceeds 63 characters: shorten site_id."
    }
  }

  tags = {
    Application = "simple-file-server"
    Site        = var.site_id
    ManagedBy   = "terraform"
    Purpose     = "terraform-state"
  }
}

resource "aws_s3_bucket_versioning" "tfstate" {
  bucket = aws_s3_bucket.tfstate.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "tfstate" {
  bucket                  = aws_s3_bucket.tfstate.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "tfstate" {
  bucket = aws_s3_bucket.tfstate.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "tfstate" {
  bucket = aws_s3_bucket.tfstate.id

  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 90
    }
  }

  depends_on = [aws_s3_bucket_versioning.tfstate]
}

output "state_bucket" {
  value = aws_s3_bucket.tfstate.bucket
}
