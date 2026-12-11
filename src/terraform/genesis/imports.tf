# The fifteen resources the bootstrap root made before genesis, adopted here as they are (the bootstrap root forgets
# them with removed blocks, never destroying them: src/terraform/bootstrap/moved_to_genesis.tf). Each import is no
# change: the arguments in main.tf and iam.tf are the bootstrap's, verbatim. Ids as the provider's import docs give
# them; IAM members as "<resource> <role> <member>[ <condition title>]" (tpgiamresource, iamMemberImport).
#
# Import blocks stay after genesis: once a resource is in this root's state, its import block is a no-op.

data "google_project" "this" {
  project_id = var.project_id
}

locals {
  pools = "projects/${var.project_id}/locations/global/workloadIdentityPools"
  # A principalSet names the pool by project number, as Google writes it into the account's IAM policy.
  pool_principal = "principalSet://iam.googleapis.com/projects/${data.google_project.this.number}/locations/global/workloadIdentityPools"
  plan_sa        = "${var.service}-tf-plan@${var.project_id}.iam.gserviceaccount.com"
  apply_sa       = "${var.service}-tf-apply@${var.project_id}.iam.gserviceaccount.com"
  plans_bucket   = "${var.project_id}-tf-plans"
}

import {
  to = google_iam_workload_identity_pool.tf_plan
  id = "${local.pools}/github-tf-plan"
}

import {
  to = google_iam_workload_identity_pool_provider.tf_plan
  id = "${local.pools}/github-tf-plan/providers/github"
}

import {
  to = google_service_account.tf_plan
  id = "projects/${var.project_id}/serviceAccounts/${local.plan_sa}"
}

import {
  to = google_service_account_iam_member.tf_plan_from_github
  id = "projects/${var.project_id}/serviceAccounts/${local.plan_sa} roles/iam.workloadIdentityUser ${local.pool_principal}/github-tf-plan/attribute.repository_id/${var.github_repository_id}"
}

import {
  to = google_iam_workload_identity_pool.tf_apply
  id = "${local.pools}/github-tf-apply"
}

import {
  to = google_iam_workload_identity_pool_provider.tf_apply
  id = "${local.pools}/github-tf-apply/providers/github"
}

import {
  to = google_service_account.tf_apply
  id = "projects/${var.project_id}/serviceAccounts/${local.apply_sa}"
}

import {
  to = google_service_account_iam_member.tf_apply_from_github
  id = "projects/${var.project_id}/serviceAccounts/${local.apply_sa} roles/iam.workloadIdentityUser ${local.pool_principal}/github-tf-apply/attribute.environment/${var.apply_environment}"
}

import {
  to = google_storage_bucket.tf_plans
  id = local.plans_bucket
}

import {
  to = google_storage_bucket_iam_member.tf_plan_state
  id = "b/${var.state_bucket} roles/storage.objectViewer serviceAccount:${local.plan_sa} main-root-state-only"
}

import {
  to = google_storage_bucket_iam_member.tf_apply_state
  id = "b/${var.state_bucket} roles/storage.objectAdmin serviceAccount:${local.apply_sa} main-root-state-only"
}

import {
  to = google_project_iam_custom_role.tf_plan_object
  id = "projects/${var.project_id}/roles/tfApplyPlanObject"
}

import {
  to = google_storage_bucket_iam_member.tf_plan_plans
  id = "b/${local.plans_bucket} roles/storage.objectCreator serviceAccount:${local.plan_sa}"
}

import {
  to = google_storage_bucket_iam_member.tf_apply_plans
  id = "b/${local.plans_bucket} projects/${var.project_id}/roles/tfApplyPlanObject serviceAccount:${local.apply_sa}"
}

import {
  to = google_billing_account_iam_member.tf_apply
  id = "${var.billing_account} roles/billing.costsManager serviceAccount:${local.apply_sa}"
}
