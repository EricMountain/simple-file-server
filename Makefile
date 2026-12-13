# Deployment-specific settings (AWS profile, region, sync source) live in
# private/config.mk, a separate repository. See private.example/ and README.md.
-include private/config.mk

TF           := terraform -chdir=terraform
KEYS         := private/keys
SYNC_PROFILE ?= sfs-$(TF_VAR_site_id)-sync
SRC          ?=

.PHONY: help check-private link bootstrap init plan apply keys push-key credentials passphrase pattern practice show-pattern unlock deploy-web sync sync-verify tiering test fmt

help:
	@grep -hE '^[a-z-]+:.*?## ' $(firstword $(MAKEFILE_LIST)) | awk -F':.*?## ' '{printf "  %-14s %s\n", $$1, $$2}'

check-private:
	@test -f private/terraform.tfvars || { echo "private/ is missing: clone your private repo there, or copy private.example/ (see README)"; exit 1; }
	@test -n "$(TF_VAR_site_id)" || { echo "set TF_VAR_site_id in private/config.mk"; exit 1; }
	@grep -q '"sfs-$(TF_VAR_site_id)-tfstate-' private/backend.hcl || { echo "private/backend.hcl: bucket must be sfs-$(TF_VAR_site_id)-tfstate-<account id>-<region>-an"; exit 1; }

link: check-private ## Symlink private/ config where Terraform expects it
	ln -sfn ../private/terraform.tfvars terraform/terraform.tfvars
	ln -sfn ../private/backend.hcl terraform/backend.hcl

bootstrap: check-private ## One-time: create the Terraform state bucket (state kept in private/)
	terraform -chdir=terraform/bootstrap init && terraform -chdir=terraform/bootstrap apply

init: link ## terraform init with private/backend.hcl
	$(TF) init -backend-config=backend.hcl

plan: link ## terraform plan
	$(TF) plan

apply: link ## terraform apply
	$(TF) apply

keys: check-private ## Generate a new CloudFront signing key pair (rotation logs everyone out)
	@test ! -e $(KEYS)/cloudfront_private.pem || { echo "$(KEYS)/cloudfront_private.pem exists; push or delete it first"; exit 1; }
	mkdir -p $(KEYS)
	umask 077 && openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out $(KEYS)/cloudfront_private.pem
	openssl pkey -in $(KEYS)/cloudfront_private.pem -pubout -out $(KEYS)/cloudfront_public.pem
	@echo "Next: make apply, then make push-key"

push-key: check-private ## Store the private signing key in the auth secret and delete the local copy
	tools/admin.py push-key --shred $(KEYS)/cloudfront_private.pem

credentials: check-private ## Set passphrase and grid pattern
	tools/admin.py set-credentials

passphrase: check-private ## Change only the passphrase (enough when grid_code = false)
	tools/admin.py set-credentials --passphrase-only

pattern: check-private ## Change only the grid pattern
	tools/admin.py set-credentials --pattern-only

practice: check-private ## Drill the grid code offline
	tools/admin.py practice

show-pattern: check-private ## Print the stored grid pattern
	tools/admin.py show-pattern

unlock: check-private ## Clear the failed-login lockout
	tools/admin.py unlock

deploy-web: check-private ## Upload the login page and browser app
	$(eval BUCKET := $(shell $(TF) output -raw bucket))
	aws s3 sync web/login s3://$(BUCKET)/login --delete --cache-control no-cache
	aws s3 sync web/app s3://$(BUCKET)/app --delete --cache-control no-cache
	aws s3 cp web/index.html s3://$(BUCKET)/index.html --cache-control no-cache --content-type "text/html; charset=utf-8"

sync: check-private ## Sync SRC (from private/config.mk or SRC=<dir>) to the bucket
	@test -n "$(SRC)" || { echo "set SRC in private/config.mk or pass SRC=~/path/to/tree"; exit 1; }
	AWS_PROFILE=$(SYNC_PROFILE) tools/sync.py "$(SRC)" --bucket $$($(TF) output -raw bucket)

sync-verify: check-private ## Like sync, and repair drift against a full bucket listing
	@test -n "$(SRC)" || { echo "set SRC in private/config.mk or pass SRC=~/path/to/tree"; exit 1; }
	AWS_PROFILE=$(SYNC_PROFILE) tools/sync.py "$(SRC)" --verify --bucket $$($(TF) output -raw bucket)

tiering: ## Estimate whether S3 Intelligent-Tiering would pay off for SRC (settings: private/tiering.toml)
	tools/tiering.py $(if $(SRC),"$(SRC)")

test: ## Unit tests for the auth logic
	node auth/test.mjs

fmt: ## Format Terraform
	terraform fmt -recursive terraform
