data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  name_prefix = "${var.app_name}-${var.site_id}"
  account_id  = data.aws_caller_identity.current.account_id

  # Account-regional S3 namespace suffix (see s3.tf).
  site_bucket = "${local.name_prefix}-${local.account_id}-${data.aws_region.current.region}-an"

  tags = {
    Application = "simple-file-server"
    Site        = var.site_id
    ManagedBy   = "terraform"
  }

  # Bucket key layout:
  #   index.html, app/*      the browser app (private: needs cookies)
  #   login/*                login page assets (public)
  #   _index/manifest.json   file listing written by tools/sync.py (private)
  #   files/*                the synced tree (private)
  files_prefix = "files/"
  index_prefix = "_index/"
}
