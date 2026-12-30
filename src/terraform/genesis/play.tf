# Who may sign in as the Play upload key's two accounts (src/terraform/play.tf makes them and grants them the one
# secret). Each sits behind its own pool, like the four pipeline accounts above, and for the same reason: not the
# main root's `github` pool, whose grant lets every identity in it act as the deploy account, so a provider added
# there would hand the deploy account to these workflows (and these accounts to deploy.yml).
#
#   play_keygen  only .github/workflows/play-upload-key.yml on main, run by hand (workflow_dispatch)
#   play_sign    only .github/workflows/android.yml on main, run by hand, in its sign job (environment play-upload)
#
# job_workflow_ref as well as workflow_ref, as above: a job of main's file that called a reusable workflow would
# otherwise get the token for code that isn't that file. The gate is the owner's dispatch from main (GitHub lets only
# people with write access dispatch) and this pin to one file on main, which only a reviewed merge changes.
# play_sign also pins the token's `environment` claim to play-upload. That tells android.yml's jobs apart: only the
# sign job names that environment, so the internal job (play-internal, which holds id-token: write for the Play API)
# can't sign in as play_sign. It is not relied on as an approval: the environment's protection rules can't be set or
# read from Terraform here (no GitHub provider), so any reviewer the owner adds there is an extra gate, not this one.
# The accounts exist before this runs: the main root's terraform-apply makes them (bootstrap-genesis.yml checks).

locals {
  on_main_by_hand = "assertion.ref == 'refs/heads/main' && assertion.event_name == 'workflow_dispatch'"
  play_workflows = {
    keygen = "${local.workflows}/play-upload-key.yml@refs/heads/main"
    sign   = "${local.workflows}/android.yml@refs/heads/main"
  }
  play_accounts = {
    keygen = "projects/${var.project_id}/serviceAccounts/${var.service}-play-keygen@${var.project_id}.iam.gserviceaccount.com"
    sign   = "projects/${var.project_id}/serviceAccounts/${var.service}-play-sign@${var.project_id}.iam.gserviceaccount.com"
  }
}

# --- Generate the upload key: play-upload-key.yml on main, by hand ---------------------------------------------------

resource "google_iam_workload_identity_pool" "play_keygen" {
  workload_identity_pool_id = "github-play-keygen"
  display_name              = "GitHub Play upload key"
  description               = "Adds the Play upload key once, from play-upload-key.yml on main. Managed in src/terraform/genesis."
}

resource "google_iam_workload_identity_pool_provider" "play_keygen" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.play_keygen.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository_id" = "assertion.repository_id"
  }
  attribute_condition = join(" && ", [
    local.repo_claims,
    local.on_main_by_hand,
    "assertion.workflow_ref == '${local.play_workflows.keygen}'",
    "assertion.job_workflow_ref == '${local.play_workflows.keygen}'",
  ])
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "play_keygen_from_github" {
  service_account_id = local.play_accounts.keygen
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.play_keygen.name}/attribute.repository_id/${var.github_repository_id}"
}

# --- Sign with the upload key: android.yml on main, by hand ----------------------------------------------------------

resource "google_iam_workload_identity_pool" "play_sign" {
  workload_identity_pool_id = "github-play-sign"
  display_name              = "GitHub Play signing"
  description               = "Reads the Play upload key to sign a bundle, from android.yml on main. Managed in src/terraform/genesis."
}

resource "google_iam_workload_identity_pool_provider" "play_sign" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.play_sign.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository_id" = "assertion.repository_id"
  }
  attribute_condition = join(" && ", [
    local.repo_claims,
    local.on_main_by_hand,
    "assertion.workflow_ref == '${local.play_workflows.sign}'",
    "assertion.job_workflow_ref == '${local.play_workflows.sign}'",
    "assertion.environment == '${var.play_sign_environment}'",
  ])
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "play_sign_from_github" {
  service_account_id = local.play_accounts.sign
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.play_sign.name}/attribute.repository_id/${var.github_repository_id}"
}
