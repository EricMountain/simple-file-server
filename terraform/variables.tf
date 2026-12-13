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

variable "domain_name" {
  description = "Hostname the site is served from, e.g. files.example.com."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9.-]+\\.[a-z]{2,}$", var.domain_name))
    error_message = "Expected a bare hostname without scheme or trailing slash."
  }
}

variable "hosted_zone_name" {
  description = "Route 53 public hosted zone the domain lives in."
  type        = string
}

variable "aws_region" {
  type    = string
  default = "eu-west-3"
}

variable "aws_profile" {
  description = "Leave null and set AWS_PROFILE in the environment instead."
  type        = string
  default     = null
}

variable "app_name" {
  description = "First part of every AWS resource name, site_id follows it. Short because bucket, role and function names have length limits."
  type        = string
  default     = "sfs"
}

variable "session_hours" {
  description = "Lifetime of the signed cookies issued at login."
  type        = number
  default     = 2
}

variable "bind_session_to_ip" {
  description = <<-EOT
    Put an IpAddress condition in the signed-cookie policy, so a stolen cookie only
    works from the IP that logged in. CloudFront only supports IPv4 in such policies,
    so enabling this also disables IPv6 on the distribution. Changing network
    (e.g. home -> phone tether) means logging in again.
  EOT
  type        = bool
  default     = false
}

variable "grid_code" {
  description = <<-EOT
    Require the grid code (pattern-based second factor) at login. Set to false to
    sign in with the passphrase alone; the login page then hides the grid.
  EOT
  type        = bool
  default     = true
}

variable "lockout_threshold" {
  description = "Failed logins before the exponential lockout starts."
  type        = number
  default     = 5
}

variable "alert_email" {
  description = "Email notified on every successful login and on lockout. Null disables alerts."
  type        = string
  default     = null
}

variable "auth_reserved_concurrency" {
  description = "Reserved concurrency for the auth Lambda; caps abuse cost. Set to -1 (unreserved) if the account's concurrency quota is too low to reserve any."
  type        = number
  default     = 2
}
