# Four accounts, each behind its own workload identity pool. Not the main root's `github` pool (deploy.tf): every
# identity in that pool may impersonate the deploy account, so a provider added there would hand it to PR tokens.
#   tf_plan       reads src/terraform (pull requests' terraform-plan.yml; terraform-apply.yml's plan job on main)
#   tf_apply      applies src/terraform (terraform-apply.yml on main, in the terraform-apply environment)
#   tf_boot_plan  plans src/terraform/bootstrap without reading the cloud: its state only (bootstrap-plan.yml on pull
#                 requests; bootstrap-apply.yml's plan job on main)
#   tf_boot       applies src/terraform/bootstrap (bootstrap-apply.yml on main, in the bootstrap-apply environment)
# The first two were the bootstrap root's until genesis (imports.tf); the last two are new. Imported resources keep
# their arguments exactly as the bootstrap wrote them (their descriptions still say "src/terraform/bootstrap"), so the
# import is no change at all: the genesis run refuses a plan that updates anything.
#
# The conditions read GitHub's OIDC token claims. workflow_ref is "<owner>/<repo>/<path>@<ref>" of the top-level
# workflow; a pull request's is ".../terraform-plan.yml@refs/pull/<n>/merge". `environment` is in the token only for a
# job that passed that environment's protection rules, so each apply condition ties GCP access to the Approve.
# Fork pull requests get no OIDC token from GitHub at all; pull_request_target is excluded by the event_name pins.

locals {
  repo_claims = join(" && ", [
    "assertion.repository_id == '${var.github_repository_id}'",
    "assertion.repository_owner_id == '${var.github_repository_owner_id}'",
    "assertion.repository == '${var.github_repo}'",
    "assertion.runner_environment == 'github-hosted'",
  ])
  workflows      = "${var.github_repo}/.github/workflows"
  on_main        = "assertion.ref == 'refs/heads/main' && (assertion.event_name == 'push' || assertion.event_name == 'workflow_dispatch')"
  apply_workflow = "${local.workflows}/terraform-apply.yml@refs/heads/main"
  boot_workflow  = "${local.workflows}/bootstrap-apply.yml@refs/heads/main"

  # job_workflow_ref as well as workflow_ref: a job of main's file that called a reusable workflow (at any ref) would
  # otherwise get the token for code that isn't that file.
  apply_file = "assertion.workflow_ref == '${local.apply_workflow}' && assertion.job_workflow_ref == '${local.apply_workflow}'"
  boot_file  = "assertion.workflow_ref == '${local.boot_workflow}' && assertion.job_workflow_ref == '${local.boot_workflow}'"

  # A pull request's run of one plan workflow, from this repository's branches.
  pr_run = { for f in ["terraform-plan.yml", "bootstrap-plan.yml"] : f => "(assertion.event_name == 'pull_request' && assertion.ref.startsWith('refs/pull/') && assertion.workflow_ref.startsWith('${local.workflows}/${f}@refs/pull/') && assertion.job_workflow_ref == assertion.workflow_ref)" }

  # The plan account's runs, exactly these two: a pull request's terraform-plan.yml, and the plan job of
  # terraform-apply.yml on main (a push, or a run by hand).
  plan_runs = [local.pr_run["terraform-plan.yml"], "(${local.on_main} && ${local.apply_file})"]
  # The bootstrap plan account's: a pull request's bootstrap-plan.yml, and bootstrap-apply.yml's plan job on main.
  boot_plan_runs = [local.pr_run["bootstrap-plan.yml"], "(${local.on_main} && ${local.boot_file})"]
}

# --- Plan: read only. This repository's pull requests and the apply workflow on main; never a fork or other file --

resource "google_iam_workload_identity_pool" "tf_plan" {
  workload_identity_pool_id = "github-tf-plan"
  display_name              = "GitHub Terraform plan"
  description               = "Read-only Terraform plans from this repository's PRs and main. Managed in src/terraform/bootstrap."
}

resource "google_iam_workload_identity_pool_provider" "tf_plan" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.tf_plan.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository_id" = "assertion.repository_id"
  }
  attribute_condition = join(" && ", [local.repo_claims, "(${join(" || ", local.plan_runs)})"])
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account" "tf_plan" {
  account_id   = "${var.service}-tf-plan"
  display_name = "Terraform plan (GitHub Actions, read only)"
}

resource "google_service_account_iam_member" "tf_plan_from_github" {
  service_account_id = google_service_account.tf_plan.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.tf_plan.name}/attribute.repository_id/${var.github_repository_id}"
}

# --- Apply: write. Only terraform-apply.yml on main, only in a job running in the terraform-apply environment --------

resource "google_iam_workload_identity_pool" "tf_apply" {
  workload_identity_pool_id = "github-tf-apply"
  display_name              = "GitHub Terraform apply"
  description               = "Terraform apply from main after the environment's Approve. Managed in src/terraform/bootstrap."
}

resource "google_iam_workload_identity_pool_provider" "tf_apply" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.tf_apply.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository_id" = "assertion.repository_id"
    "attribute.environment"   = "assertion.environment"
  }
  attribute_condition = join(" && ", [
    local.repo_claims,
    local.on_main,
    local.apply_file,
    "assertion.environment == '${var.apply_environment}'",
  ])
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account" "tf_apply" {
  account_id   = "${var.service}-tf-apply"
  display_name = "Terraform apply (GitHub Actions, after Approve)"
}

resource "google_service_account_iam_member" "tf_apply_from_github" {
  service_account_id = google_service_account.tf_apply.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.tf_apply.name}/attribute.environment/${var.apply_environment}"
}

# --- Bootstrap plan: the bootstrap's state only. Pull requests' bootstrap-plan.yml and bootstrap-apply.yml's plan job

resource "google_iam_workload_identity_pool" "tf_boot_plan" {
  workload_identity_pool_id = "github-tf-boot-plan"
  display_name              = "GitHub bootstrap plan"
  description               = "Plans of src/terraform/bootstrap from its state (no refresh). Managed in src/terraform/genesis."
}

resource "google_iam_workload_identity_pool_provider" "tf_boot_plan" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.tf_boot_plan.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository_id" = "assertion.repository_id"
  }
  attribute_condition = join(" && ", [local.repo_claims, "(${join(" || ", local.boot_plan_runs)})"])
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account" "tf_boot_plan" {
  account_id   = "${var.service}-tf-boot-plan"
  display_name = "Bootstrap plan (GitHub Actions, its state only)"
}

resource "google_service_account_iam_member" "tf_boot_plan_from_github" {
  service_account_id = google_service_account.tf_boot_plan.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.tf_boot_plan.name}/attribute.repository_id/${var.github_repository_id}"
}

# --- Bootstrap apply: only bootstrap-apply.yml on main, only in a job running in the bootstrap-apply environment -----

resource "google_iam_workload_identity_pool" "tf_boot" {
  workload_identity_pool_id = "github-tf-boot"
  display_name              = "GitHub bootstrap apply"
  description               = "Applies src/terraform/bootstrap from main after the environment's Approve. Managed in src/terraform/genesis."
}

resource "google_iam_workload_identity_pool_provider" "tf_boot" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.tf_boot.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository_id" = "assertion.repository_id"
    "attribute.environment"   = "assertion.environment"
  }
  attribute_condition = join(" && ", [
    local.repo_claims,
    local.on_main,
    local.boot_file,
    "assertion.environment == '${var.bootstrap_environment}'",
  ])
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account" "tf_boot" {
  account_id   = "${var.service}-tf-boot"
  display_name = "Bootstrap apply (GitHub Actions, after Approve)"
}

resource "google_service_account_iam_member" "tf_boot_from_github" {
  service_account_id = google_service_account.tf_boot.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.tf_boot.name}/attribute.environment/${var.bootstrap_environment}"
}

# --- Where the apply workflows' saved plans wait for the Approve ----------------------------------------------------
# A saved plan holds every variable in clear, so it never goes to a GitHub artifact (public on a public repository).
# The plan accounts may only create objects here (no read, no overwrite); the apply accounts may only read and delete
# them (no list, no write). The bootstrap's plans go under bootstrap/, and its accounts reach nothing else.

resource "google_storage_bucket" "tf_plans" {
  name                        = "${var.project_id}-tf-plans"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # The apply job deletes its plan once applied; anything left goes after a day (a plan older than that is refused
  # anyway), with no soft-delete copy kept: a plan holds every variable in clear.
  soft_delete_policy {
    retention_duration_seconds = 0
  }
  lifecycle_rule {
    condition {
      age = 1
    }
    action {
      type = "Delete"
    }
  }
}
