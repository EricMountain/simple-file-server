# Access control lives here: the default behaviour requires CloudFront signed
# cookies (trusted key group), checked by CloudFront itself on every request. The
# only unauthenticated paths are /login/* (static form) and /auth/* (the Lambda that
# checks credentials and issues the cookies).

resource "aws_acm_certificate" "site" {
  provider          = aws.us_east_1
  domain_name       = var.domain_name
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_acm_certificate_validation" "site" {
  provider                = aws.us_east_1
  certificate_arn         = aws_acm_certificate.site.arn
  validation_record_fqdns = [for r in aws_route53_record.cert_validation : r.fqdn]
}

# --- Signing key -------------------------------------------------------------
# The private half never touches Terraform state: `make keys` generates the pair,
# the public PEM is read here, and tools/admin.py pushes the private PEM into the
# auth secret. Rotating (make keys + apply + push) logs every session out.

resource "aws_cloudfront_public_key" "signing" {
  name_prefix = "${local.name_prefix}-"
  encoded_key = file("${path.module}/../private/keys/cloudfront_public.pem")
  comment     = "Signs session cookies for ${var.domain_name}"

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_cloudfront_key_group" "signing" {
  name    = "${local.name_prefix}-sessions"
  items   = [aws_cloudfront_public_key.signing.id]
  comment = "Session cookies issued by the auth Lambda"
}

# --- Origin access -----------------------------------------------------------

resource "aws_cloudfront_origin_access_control" "s3" {
  name                              = "${local.name_prefix}-s3"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

resource "aws_cloudfront_origin_access_control" "lambda" {
  name                              = "${local.name_prefix}-lambda"
  origin_access_control_origin_type = "lambda"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# --- Policies ----------------------------------------------------------------

# One user, mostly large downloads: edge caching buys nothing and would serve
# stale files after a sync. Signed cookies are validated before any cache lookup
# anyway, so this is about freshness, not security.
data "aws_cloudfront_cache_policy" "caching_disabled" {
  name = "Managed-CachingDisabled"
}

# The auth Lambda needs content-type and the viewer's IP for cookie binding. Host
# must NOT be forwarded to a function URL. x-amz-content-sha256 (mandatory for
# POST through OAC to a function URL) is reserved: CloudFront rejects it here, but
# reads it from the viewer request when OAC signs, so clients just send it.
resource "aws_cloudfront_origin_request_policy" "auth" {
  name = "${local.name_prefix}-auth"

  # CloudFront strips Set-Cookie from origin responses for cookies it doesn't
  # forward, so without this list login "succeeds" but no session cookie arrives.
  cookies_config {
    cookie_behavior = "whitelist"
    cookies {
      items = ["CloudFront-Policy", "CloudFront-Signature", "CloudFront-Key-Pair-Id"]
    }
  }

  headers_config {
    header_behavior = "whitelist"
    headers {
      items = ["content-type", "CloudFront-Viewer-Address"]
    }
  }

  query_strings_config {
    query_string_behavior = "none"
  }
}

resource "aws_cloudfront_response_headers_policy" "security" {
  name = "${local.name_prefix}-security"

  security_headers_config {
    strict_transport_security {
      access_control_max_age_sec = 63072000
      include_subdomains         = false
      preload                    = false
      override                   = true
    }

    content_type_options {
      override = true
    }

    frame_options {
      frame_option = "DENY"
      override     = true
    }

    referrer_policy {
      referrer_policy = "no-referrer"
      override        = true
    }

    content_security_policy {
      content_security_policy = join("; ", [
        "default-src 'self'",
        "img-src 'self' data: blob:",
        "media-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
      ])
      override = true
    }
  }

  custom_headers_config {
    items {
      header   = "X-Robots-Tag"
      value    = "noindex, nofollow, noarchive"
      override = true
    }
  }
}

# --- Distribution ------------------------------------------------------------

resource "aws_cloudfront_distribution" "site" {
  enabled             = true
  comment             = var.domain_name
  aliases             = [var.domain_name]
  default_root_object = "index.html"
  price_class         = "PriceClass_100"
  http_version        = "http2and3"

  # IP-bound cookie policies only support IPv4.
  is_ipv6_enabled = !var.bind_session_to_ip

  origin {
    origin_id                = "s3"
    domain_name              = aws_s3_bucket.site.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.s3.id
  }

  origin {
    origin_id                = "auth"
    domain_name              = trimsuffix(trimprefix(aws_lambda_function_url.auth.function_url, "https://"), "/")
    origin_access_control_id = aws_cloudfront_origin_access_control.lambda.id

    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }

  # Everything not matched below: requires a valid signed cookie.
  default_cache_behavior {
    target_origin_id           = "s3"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = data.aws_cloudfront_cache_policy.caching_disabled.id
    response_headers_policy_id = aws_cloudfront_response_headers_policy.security.id
    trusted_key_groups         = [aws_cloudfront_key_group.signing.id]
  }

  ordered_cache_behavior {
    path_pattern               = "/login/*"
    target_origin_id           = "s3"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = data.aws_cloudfront_cache_policy.caching_disabled.id
    response_headers_policy_id = aws_cloudfront_response_headers_policy.security.id
  }

  ordered_cache_behavior {
    path_pattern               = "/auth/*"
    target_origin_id           = "auth"
    viewer_protocol_policy     = "https-only"
    allowed_methods            = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = data.aws_cloudfront_cache_policy.caching_disabled.id
    origin_request_policy_id   = aws_cloudfront_origin_request_policy.auth.id
    response_headers_policy_id = aws_cloudfront_response_headers_policy.security.id
  }

  # A missing/expired/invalid cookie yields 403: show the login form at the
  # requested URL, so login.js can return there afterwards. The auth Lambda must
  # therefore never answer 403 itself (it uses 401/429).
  custom_error_response {
    error_code            = 403
    response_code         = 403
    response_page_path    = "/login/index.html"
    error_caching_min_ttl = 0
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    acm_certificate_arn      = aws_acm_certificate_validation.site.certificate_arn
    ssl_support_method       = "sni-only"
    minimum_protocol_version = "TLSv1.2_2021"
  }
}
