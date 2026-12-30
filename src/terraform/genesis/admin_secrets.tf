# Who may fill the admin's three secrets (ADMIN_SESSION_SECRET, ADMIN_ENROLL_TOKEN, ADMIN_HF_TOKEN; admin.tf): only
# .github/workflows/admin-secrets.yml on main, run by hand, in its job of the `terraform-apply` environment
# (docs/admin/README.md, "Deploying"). The main root (admin.tf) grants this account, on those three secrets only, the
# right to add versions and read their metadata: never a value (no secretAccessor), nothing project-wide.
#
# Its own pool, like the Play upload key's (play.tf) and for the same reason: not the main root's `github` pool, whose
# grant lets every identity in it act as the deploy account. The provider pins the repository and owner ids, a
# GitHub-hosted runner, a dispatch from main, workflow_ref and job_workflow_ref to that one file on main, and the
# token's `environment` claim to terraform-apply (present only for a job that passed that environment's protection).
# The environment's required reviewer, set in GitHub, is an extra gate the code can't read here (no GitHub provider).
#
# Unlike the Play accounts, the account is made here, not by the main root: the main root's plan reads the admin's
# control plane only after this genesis run and the bootstrap's apply (admin_control.tf), so a main-root account
# would not exist when this run needs it, and the run would refuse. The main root names it by its fixed email.

locals {
  admin_secrets_workflow = "${local.workflows}/admin-secrets.yml@refs/heads/main"
  # Not a variable: the plan guard refuses to print an address that contains a variable's value, and this one's would
  # be in every admin_secrets address, so `expect` would hide which line of the plan is wrong.
  admin_secrets_environment = "terraform-apply"
}

resource "google_service_account" "admin_secrets" {
  account_id   = "${var.service}-admin-secrets"
  display_name = "admin.registry.coffee: fill its secrets (GitHub Actions, by hand)"
}

resource "google_iam_workload_identity_pool" "admin_secrets" {
  workload_identity_pool_id = "github-admin-secrets"
  display_name              = "GitHub admin secrets"
  description               = "Adds the admin's secret versions, from admin-secrets.yml on main. Managed in src/terraform/genesis."
}

resource "google_iam_workload_identity_pool_provider" "admin_secrets" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.admin_secrets.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository_id" = "assertion.repository_id"
  }
  attribute_condition = join(" && ", [
    local.repo_claims,
    local.on_main_by_hand,
    "assertion.workflow_ref == '${local.admin_secrets_workflow}'",
    "assertion.job_workflow_ref == '${local.admin_secrets_workflow}'",
    "assertion.environment == '${local.admin_secrets_environment}'",
  ])
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "admin_secrets_from_github" {
  service_account_id = google_service_account.admin_secrets.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.admin_secrets.name}/attribute.repository_id/${var.github_repository_id}"
}
