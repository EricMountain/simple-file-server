terraform {
  # Partial configuration: the bucket name carries the account ID, so it lives in
  # backend.hcl (gitignored) rather than here.
  #
  #   terraform init -backend-config=backend.hcl
  #
  # Locking uses S3 conditional writes (use_lockfile); no DynamoDB lock table.
  backend "s3" {}
}
