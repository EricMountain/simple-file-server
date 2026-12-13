# Included by the top-level Makefile.

# Part of every AWS resource name, so several sites can share an account.
# Must match the state bucket in backend.hcl. Changing it replaces everything.
export TF_VAR_site_id := mysite

# Admin credentials for terraform, deploy-web and admin.py.
export AWS_PROFILE := your-admin-profile
export AWS_REGION := eu-west-3

# Least-privilege profile for `make sync` (see terraform/iam.tf). Defaults to
# sfs-$(TF_VAR_site_id)-sync; uncomment to override.
# SYNC_PROFILE :=

# The local tree to publish. Set it here, or pass SRC=... to make.
SRC ?=
