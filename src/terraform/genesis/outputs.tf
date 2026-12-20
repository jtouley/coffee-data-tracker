# The repository variables the Terraform workflows read (docs/app/RUNNING.md, "Changing the infrastructure"). None is
# a secret. The bootstrap workflows need none of their own: they derive their providers from GCP_TF_PLAN_PROVIDER's
# project number and the fixed pool ids above (bootstrap-plan.yml, bootstrap-apply.yml).

output "github_variables" {
  description = "Repository variables for terraform-plan.yml and terraform-apply.yml: name => value."
  value = {
    GCP_TF_PLAN_PROVIDER  = google_iam_workload_identity_pool_provider.tf_plan.name
    GCP_TF_PLAN_SA        = google_service_account.tf_plan.email
    GCP_TF_APPLY_PROVIDER = google_iam_workload_identity_pool_provider.tf_apply.name
    GCP_TF_APPLY_SA       = google_service_account.tf_apply.email
    TF_STATE_BUCKET       = var.state_bucket
    TF_PLANS_BUCKET       = google_storage_bucket.tf_plans.name
  }
}

output "bootstrap_identities" {
  description = "The bootstrap workflows' providers and accounts, for the genesis run's summary."
  value = {
    plan_provider  = google_iam_workload_identity_pool_provider.tf_boot_plan.name
    plan_account   = google_service_account.tf_boot_plan.email
    apply_provider = google_iam_workload_identity_pool_provider.tf_boot.name
    apply_account  = google_service_account.tf_boot.email
  }
}
