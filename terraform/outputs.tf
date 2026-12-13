output "url" {
  value = "https://${var.domain_name}/"
}

output "bucket" {
  value = aws_s3_bucket.site.bucket
}

output "distribution_id" {
  value = aws_cloudfront_distribution.site.id
}

output "auth_secret_arn" {
  value = aws_secretsmanager_secret.auth.arn
}

output "auth_table" {
  value = aws_dynamodb_table.auth.name
}

output "sync_role_arn" {
  value = aws_iam_role.sync.arn
}
