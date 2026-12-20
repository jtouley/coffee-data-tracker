# The bootstrap root: which roles GitHub's plan and apply accounts hold for src/terraform/. It only grants. Who those
# accounts are, what every custom role holds, whom the apply account may act as, where their state and saved plans
# live and the billing grant are the genesis root's (src/terraform/genesis), which nothing applied through GitHub can
# change. This root is applied only by .github/workflows/bootstrap-apply.yml, after
# jtouleyrou's approval, and planned on every pull request that changes it (bootstrap-plan.yml).
#
# What each account may do, read from what src/terraform/ manages:
#   APIs (google_project_service); the deploy pool and provider; five service accounts and IAM on two of them; the
#   image repository and its IAM; eight empty secrets and their IAM; the Cloud Run service, its IAM and its domain
#   mapping; the usage collector's service and its IAM, and one log exclusion (usage.tf); the ingestion network
#   (network, two subnets, router, two NATs, two static addresses); the staging bucket and its IAM; the Cloud Run jobs
#   and their IAM; Cloud Scheduler jobs; a notification channel, alert policies (the log-based ones with a Logging
#   notification rule underneath) and an uptime check; the billing budget; `data.google_project`; and the admin's
#   (admin.tf, admin_control.tf): its account, secrets, two buckets and their IAM, and a Cloud SQL instance, database
#   and IAM user that already exist (made by the owner's break-glass apply), so the apply account updates them and
#   never creates an instance or a bucket.
# Specific roles throughout: no owner, editor, projectIamAdmin, workloadIdentityPoolAdmin, roleAdmin or
# serviceAccountKeyAdmin. A missing permission fails closed, with a 403 that names it.
#
# What neither account can do: write a workload identity pool or provider, a custom role, the project's IAM policy,
# IAM on any service account (so who may act as the deploy, plan or apply account never changes through the
# pipeline: the guard refuses those changes too), these two buckets' IAM or the billing account's; delete a service
# account.
#
# What the apply account CAN do once an apply is approved, because the main root manages it: set IAM on the secrets (so
# grant itself or anyone a secret's value), the image repository, the Cloud Run service and jobs, the staging bucket (so
# reach raw ingestion data) and the admin's two buckets (so reach its sign-in records and snapshots); change any Cloud
# SQL instance's settings (authorized networks, SSL mode, flags: the guard checks none of them) and create its databases
# and users; read the image repository's images, which Cloud Run needs from whoever deploys a job or service (its role
# holds no push or delete permission itself, but its settings can set cleanup policies and its IAM can grant write); run
# any image as the runtime, ingest, scheduler, usage or admin account, which hold secret access, the staging bucket and
# (the admin's) its Cloud SQL login; and create log-based alert policies and notification channels of any type, so a
# policy whose label extractors or documentation copy log fields could send them to a channel it creates (a webhook to
# an outside address, say): a narrow, reviewable path for log content, not a sink, and the guard doesn't check channel
# types or extractors. The approval, the guard and the checks in terraform-apply.yml are the gate on all of that, not
# these roles. The plan account can read every resource's settings and IAM, and the state (the billing account id, the
# owner's email, the egress IPs), from any same-repository pull request.

locals {
  # The two accounts genesis owns (src/terraform/genesis/main.tf), by name: this root grants to them, never makes them.
  plan_member  = "serviceAccount:${var.service}-tf-plan@${var.project_id}.iam.gserviceaccount.com"
  apply_member = "serviceAccount:${var.service}-tf-apply@${var.project_id}.iam.gserviceaccount.com"

  image_repository = "projects/${var.project_id}/locations/${var.region}/repositories/${var.service}"
  staging_bucket   = "${var.project_id}-ingest-staging"

  # The admin's two buckets (admin.tf, admin_control.tf), by the names the main root gives them, keyed by plain words.
  admin_buckets = {
    state     = "${var.project_id}-admin-state"
    snapshots = "${var.project_id}-admin-snapshots"
  }

  # The admin's Cloud SQL instance (admin_control.tf), as IAM Conditions name it.
  admin_instance = "projects/${var.project_id}/instances/${var.service}-admin"
}

# --- Plan: read every resource the main root manages ----------------------------------------------------------------

resource "google_project_iam_member" "tf_plan" {
  for_each = toset([
    "roles/browser",                           # resourcemanager.projects.get: data.google_project, the provider
    "roles/serviceusage.serviceUsageConsumer", # read enabled APIs; use the project as quota project (user_project_override)
    "roles/iam.workloadIdentityPoolViewer",    # the deploy pool and provider
    "roles/iam.serviceAccountViewer",          # the five service accounts
    "roles/iam.securityReviewer",              # read (never set) IAM policies: accounts, secrets, repository, service, jobs, bucket
    "roles/run.viewer",                        # the service, its domain mapping, the jobs
    "roles/secretmanager.viewer",              # secrets' metadata; never a value (no versions.access)
    "roles/compute.networkViewer",             # network, subnets, router, NATs, static addresses
    "roles/cloudscheduler.viewer",             # the weekly schedule
    "roles/monitoring.viewer",                 # notification channel, alert policies, uptime check
  ])
  project = var.project_id
  role    = each.value
  member  = local.plan_member
}

# Genesis's custom roles, by id (src/terraform/genesis/iam.tf defines every custom role; this root only grants them).
resource "google_project_iam_member" "tf_plan_custom" {
  for_each = {
    log_exclusions = "projects/${var.project_id}/roles/tfPlanLogExclusions"
    cloud_sql      = "projects/${var.project_id}/roles/tfPlanCloudSql"
  }
  project = var.project_id
  role    = each.value
  member  = local.plan_member
}

resource "google_artifact_registry_repository_iam_member" "tf_plan" {
  project    = var.project_id
  location   = var.region
  repository = local.image_repository
  role       = "roles/artifactregistry.reader" # the repository's settings (cleanup policies); it never deploys a job
  member     = local.plan_member
}

resource "google_storage_bucket_iam_member" "tf_plan_staging" {
  bucket = local.staging_bucket
  role   = "projects/${var.project_id}/roles/tfPlanBucketReader"
  member = local.plan_member
}

# The admin's two buckets' settings, as for the staging bucket (their IAM through securityReviewer). Not their
# objects: sign-in records and decision snapshots.
resource "google_storage_bucket_iam_member" "tf_plan_admin_buckets" {
  for_each = local.admin_buckets
  bucket   = each.value
  role     = "projects/${var.project_id}/roles/tfPlanBucketReader"
  member   = local.plan_member
}

resource "google_project_iam_member" "tf_plan_budget" {
  project = var.project_id
  role    = "projects/${var.project_id}/roles/tfPlanBudgetReader"
  member  = local.plan_member
}

# --- Apply: change every resource the main root manages --------------------------------------------------------------

resource "google_project_iam_member" "tf_apply" {
  for_each = toset([
    "roles/browser",                              # resourcemanager.projects.get
    "roles/serviceusage.serviceUsageAdmin",       # enable the APIs in google_project_service (never disabled: disable_on_destroy = false)
    "roles/iam.workloadIdentityPoolViewer",       # read only: the deploy pool is changed by hand
    "roles/iam.securityReviewer",                 # read IAM policies, for the fresh plan the apply job compares (drift)
    "roles/run.admin",                            # the service, its IAM and domain mapping; the jobs and their IAM
    "roles/compute.networkAdmin",                 # network, subnets, router, NATs, static addresses (no instances, no firewall)
    "roles/cloudscheduler.admin",                 # the weekly schedule
    "roles/monitoring.alertPolicyEditor",         # alert policies
    "roles/monitoring.notificationChannelEditor", # the owner's email channel
    "roles/monitoring.uptimeCheckConfigEditor",   # the /healthz uptime check
  ])
  project = var.project_id
  role    = each.value
  member  = local.apply_member
}

# Genesis's custom roles, by id (src/terraform/genesis/iam.tf defines them; this root only grants them).
resource "google_project_iam_member" "tf_apply_custom" {
  for_each = {
    service_accounts = "projects/${var.project_id}/roles/tfApplyServiceAccounts"
    secrets          = "projects/${var.project_id}/roles/tfApplySecrets"
    log_exclusions   = "projects/${var.project_id}/roles/tfApplyLogExclusions"
    cloud_sql        = "projects/${var.project_id}/roles/tfApplyCloudSql"
  }
  project = var.project_id
  role    = each.value
  member  = local.apply_member
}

resource "google_artifact_registry_repository_iam_member" "tf_apply" {
  project    = var.project_id
  location   = var.region
  repository = local.image_repository
  role       = "projects/${var.project_id}/roles/tfApplyRepository"
  member     = local.apply_member
}

resource "google_storage_bucket_iam_member" "tf_apply_staging" {
  bucket = local.staging_bucket
  role   = "projects/${var.project_id}/roles/tfApplyBucketAdmin"
  member = local.apply_member
}

# The admin's two buckets' settings and IAM (the admin's and the ingest account's object grants), as for the staging
# bucket: never their objects, and no storage.buckets.create (both exist).
resource "google_storage_bucket_iam_member" "tf_apply_admin_buckets" {
  for_each = local.admin_buckets
  bucket   = each.value
  role     = "projects/${var.project_id}/roles/tfApplyBucketAdmin"
  member   = local.apply_member
}

# --- The admin's Cloud SQL grants: the owner's, here, not the pipeline's --------------------------------------------

# What admin_control.tf says lives here: connect (roles/cloudsql.client) and log in as its IAM database user
# (roles/cloudsql.instanceUser, which also holds instances.executeSql and executeSqlReadOnly), on the admin's instance
# only. Cloud SQL has no instance-level IAM policy, so these are project grants with the instance condition from Cloud
# SQL's "IAM Conditions" page; project IAM is never the pipeline's.
resource "google_project_iam_member" "admin_sql" {
  for_each = { client = "roles/cloudsql.client", instance_user = "roles/cloudsql.instanceUser" }
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${var.service}-admin-run@${var.project_id}.iam.gserviceaccount.com"
  condition {
    title       = "admin-instance-only"
    description = "The admin's control-plane instance (admin_control.tf), nothing else."
    expression  = "resource.name == '${local.admin_instance}' && resource.service == 'sqladmin.googleapis.com'"
  }
}
