# Least-privilege role for the laptop's sync tool: write the synced tree and the
# manifest, nothing else. Assume it from your normal profile, e.g. in ~/.aws/config:
#
#   [profile sfs-<site_id>-sync]
#   role_arn       = <output sync_role_arn>
#   source_profile = <your admin profile>
#
# No long-lived access keys are created.

data "aws_iam_policy_document" "sync_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${local.account_id}:root"]
    }
  }
}

resource "aws_iam_role" "sync" {
  name                 = "${local.name_prefix}-sync"
  assume_role_policy   = data.aws_iam_policy_document.sync_assume.json
  max_session_duration = 43200
}

data "aws_iam_policy_document" "sync" {
  statement {
    sid       = "ListOwnPrefixes"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.site.arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["${local.files_prefix}*", "${local.index_prefix}*"]
    }
  }

  statement {
    sid = "WriteFilesAndIndex"
    actions = [
      "s3:PutObject",
      "s3:DeleteObject",
      "s3:GetObject",
      "s3:AbortMultipartUpload",
    ]
    resources = [
      "${aws_s3_bucket.site.arn}/${local.files_prefix}*",
      "${aws_s3_bucket.site.arn}/${local.index_prefix}*",
    ]
  }
}

resource "aws_iam_role_policy" "sync" {
  name   = "sync"
  role   = aws_iam_role.sync.id
  policy = data.aws_iam_policy_document.sync.json
}
