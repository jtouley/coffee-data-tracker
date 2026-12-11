# Applied only by .github/workflows/bootstrap-apply.yml (as registry-coffee-tf-boot, after jtouleyrou's approval in the
# bootstrap-apply environment) and planned by bootstrap-plan.yml on pull requests. No root is applied from a shell
# (docs/app/RUNNING.md, "Changing the infrastructure"). The gate is never managed by what it gates: the accounts that
# plan and apply this root, and the pipeline's identities, are the genesis root's.
terraform {
  # 1.9.3 or later: moved_to_genesis.tf's removed blocks must forget without refreshing (hashicorp/terraform#35458).
  # CI pins 1.9.8.
  required_version = "~> 1.9, >= 1.9.3"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0" # the main root's constraint; .terraform.lock.hcl is a copy of its lock file
    }
  }
  # The main root's state bucket, under its own prefix:
  #   terraform init -backend-config="bucket=coffee-data-tracker-tfstate"
  backend "gcs" {
    prefix = "registry-coffee-bootstrap"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}
