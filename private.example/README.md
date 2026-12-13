# private/

Deployment-specific settings for simple-file-server. This directory is its own git
repository; the main repository ignores it, so the main repository never holds
a domain, account ID, profile name or local path.

| File | What | Used by |
|---|---|---|
| `config.mk` | `TF_VAR_site_id`, `AWS_PROFILE`, `AWS_REGION`, `SYNC_PROFILE`, `SRC` | every `make` target |
| `terraform.tfvars` | `domain_name`, `hosted_zone_name`, `aws_region`, `alert_email` | Terraform, via the `terraform/terraform.tfvars` symlink |
| `backend.hcl` | state bucket (`sfs-<site id>-tfstate-<account id>-<region>-an`) | `make init`, via a symlink |
| `tiering.toml` (optional) | settings for `make tiering`: hot/cold globs, thresholds, price overrides | `tools/tiering.py` |
| `bootstrap.tfstate` | state of the state bucket | `make bootstrap` |
| `keys/cloudfront_public.pem` | public half of the cookie-signing key | Terraform |

`keys/cloudfront_private.pem` exists only between `make keys` and `make push-key`.
It is gitignored here.

Nothing in this directory is a credential. The passphrase hash, grid pattern and
signing private key are kept in AWS Secrets Manager.
