# The genesis root: who GitHub's Terraform pipeline is, where its plans and state live, and the one grant only a
# billing administrator can make. It holds every identity that plans or applies (src/terraform and its bootstrap),
# their Workload Identity pools and providers, who may act as them, their state and saved-plan access, and the apply
# account's billing grant. Nothing that plans or applies through GitHub can change any of it: no pipeline account
# holds a permission on a pool, a provider, these accounts' IAM, the state bucket's IAM, the plans bucket's IAM or the
# billing account (tests/test_genesis.py checks the boundary, and the bootstrap guard refuses a plan that touches it).
#
# Applied once, by .github/workflows/bootstrap-genesis.yml, with a one-hour owner access token, after jtouleyrou's
# approval; it refuses to run again once src/terraform/genesis/APPLIED exists (docs/app/RUNNING.md, "Genesis"). A
# later change to this root is a change to the root of trust: a reviewed PR that lifts that refusal, and a new genesis
# run under the same approval. No root is applied from a shell.
terraform {
  # 1.9.3 or later: the bootstrap root's removed blocks for the addresses imported here must forget without refreshing
  # (hashicorp/terraform#35458); import blocks with expressions need 1.6. CI pins 1.9.8.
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
    prefix = "registry-coffee-genesis"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  # Billing account IAM needs a quota project with user credentials (the owner's token).
  user_project_override = true
  billing_project       = var.project_id
}
