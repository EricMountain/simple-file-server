# Login Lambda: issues a grid challenge, verifies passphrase + grid code (unless
# grid_code = false), and sets
# CloudFront signed cookies. Reached only through CloudFront (/auth/*) via a
# function URL locked down with OAC.

data "archive_file" "auth" {
  type        = "zip"
  source_dir  = "${path.module}/../auth"
  output_path = "${path.module}/.build/auth.zip"
  excludes    = ["test.mjs"]
}

# --- Secret ------------------------------------------------------------------
# Created empty here; tools/admin.py writes its JSON value:
#   { "cf_private_key_pem": "...",
#     "passphrase": { "salt": b64, "hash": b64, "N": .., "r": .., "p": .. },
#     "pattern": [cell indices 0..24] }   (not needed when grid_code = false)
# Keeping values out of Terraform keeps them out of state.

resource "aws_secretsmanager_secret" "auth" {
  name                    = "${local.name_prefix}/auth"
  description             = "Credentials and cookie-signing key for ${var.domain_name}"
  recovery_window_in_days = 7
}

# --- State: challenges and lockout ------------------------------------------

resource "aws_dynamodb_table" "auth" {
  name         = "${local.name_prefix}-auth"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  server_side_encryption {
    enabled = true
  }
}

# --- Alerts ------------------------------------------------------------------

resource "aws_sns_topic" "alerts" {
  count = var.alert_email == null ? 0 : 1
  name  = "${local.name_prefix}-alerts"
}

resource "aws_sns_topic_subscription" "alerts_email" {
  count     = var.alert_email == null ? 0 : 1
  topic_arn = aws_sns_topic.alerts[0].arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# --- Function ----------------------------------------------------------------

resource "aws_cloudwatch_log_group" "auth" {
  name              = "/aws/lambda/${local.name_prefix}-auth"
  retention_in_days = 90
}

data "aws_iam_policy_document" "auth_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "auth" {
  name               = "${local.name_prefix}-auth"
  assume_role_policy = data.aws_iam_policy_document.auth_assume.json
}

data "aws_iam_policy_document" "auth" {
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.auth.arn}:*"]
  }

  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.auth.arn]
  }

  statement {
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:DeleteItem",
      "dynamodb:UpdateItem",
    ]
    resources = [aws_dynamodb_table.auth.arn]
  }

  dynamic "statement" {
    for_each = aws_sns_topic.alerts
    content {
      actions   = ["sns:Publish"]
      resources = [statement.value.arn]
    }
  }
}

resource "aws_iam_role_policy" "auth" {
  name   = "auth"
  role   = aws_iam_role.auth.id
  policy = data.aws_iam_policy_document.auth.json
}

resource "aws_lambda_function" "auth" {
  function_name    = "${local.name_prefix}-auth"
  role             = aws_iam_role.auth.arn
  runtime          = "nodejs26.x"
  architectures    = ["arm64"]
  handler          = "index.handler"
  filename         = data.archive_file.auth.output_path
  source_code_hash = data.archive_file.auth.output_base64sha256
  memory_size      = 512 # scrypt needs ~64 MiB; more memory also means more CPU
  timeout          = 10

  reserved_concurrent_executions = var.auth_reserved_concurrency

  environment {
    variables = {
      TABLE_NAME        = aws_dynamodb_table.auth.name
      SECRET_ARN        = aws_secretsmanager_secret.auth.arn
      KEY_PAIR_ID       = aws_cloudfront_public_key.signing.id
      DOMAIN            = var.domain_name
      SESSION_SECONDS   = tostring(var.session_hours * 3600)
      BIND_IP           = tostring(var.bind_session_to_ip)
      LOCKOUT_THRESHOLD = tostring(var.lockout_threshold)
      GRID_CODE         = tostring(var.grid_code)
      ALERT_TOPIC_ARN   = try(aws_sns_topic.alerts[0].arn, "")
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.auth.name
  }

  depends_on = [aws_iam_role_policy.auth]
}

resource "aws_lambda_function_url" "auth" {
  function_name      = aws_lambda_function.auth.function_name
  authorization_type = "AWS_IAM"
}

# Function URLs created since Oct 2025 need both permissions for the caller.
resource "aws_lambda_permission" "cloudfront_url" {
  statement_id  = "AllowCloudFrontInvokeUrl"
  action        = "lambda:InvokeFunctionUrl"
  function_name = aws_lambda_function.auth.function_name
  principal     = "cloudfront.amazonaws.com"
  source_arn    = aws_cloudfront_distribution.site.arn
}

resource "aws_lambda_permission" "cloudfront_invoke" {
  statement_id  = "AllowCloudFrontInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.auth.function_name
  principal     = "cloudfront.amazonaws.com"
  source_arn    = aws_cloudfront_distribution.site.arn
}
