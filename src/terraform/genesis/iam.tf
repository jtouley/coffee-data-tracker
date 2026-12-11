# What the four pipeline accounts reach that no pipeline account may change: their state, their saved plans, and (the
# apply account) the billing account. The rest of what tf_plan and tf_apply may do is the bootstrap root's
# (src/terraform/bootstrap/iam.tf), applied through bootstrap-apply.yml; what tf_boot may do is here.
#
# tf_boot, the bootstrap's apply account, administers the pipeline's grants and nothing else:
#   - the bootstrap's custom roles (roles/iam.roleAdmin; the bootstrap guard refuses a delete, and a change to a role
#     this root owns);
#   - project IAM, only for the roles the bootstrap grants (roles/resourcemanager.projectIamAdmin under an IAM
#     condition on iam.googleapis.com/modifiedGrantsByRole: a grant or removal of any other role is denied, this
#     binding's own role included);
#   - IAM on the image repository, the staging bucket, the admin's two buckets and the five runtime accounts the main
#     root's resources run as (tfBootstrapResourceIam, granted on each, never project-wide);
#   - its own state (registry-coffee-bootstrap/) and its saved plans (bootstrap/ in the plans bucket).
# It holds no permission on a workload identity pool or provider, a service account's creation or keys, IAM on the
# deploy or any pipeline account, the state or plans bucket's IAM, or the billing account: so it can't change who
# signs in as what, or any resource of this root, whatever an approved plan says.

locals {
  plan_member      = "serviceAccount:${google_service_account.tf_plan.email}"
  apply_member     = "serviceAccount:${google_service_account.tf_apply.email}"
  boot_plan_member = "serviceAccount:${google_service_account.tf_boot_plan.email}"
  boot_member      = "serviceAccount:${google_service_account.tf_boot.email}"

  # A root's state objects only. The trailing slash keeps each prefix from matching another root's
  # (registry-coffee/ is not registry-coffee-bootstrap/ or registry-coffee-genesis/). Listing is checked on the bucket
  # itself, so the bucket is matched as well (object names only).
  state_condition      = "resource.type == 'storage.googleapis.com/Bucket' || resource.name.startsWith('projects/_/buckets/${var.state_bucket}/objects/${var.state_prefix}/')"
  boot_state_condition = "resource.type == 'storage.googleapis.com/Bucket' || resource.name.startsWith('projects/_/buckets/${var.state_bucket}/objects/${var.bootstrap_state_prefix}/')"
  # The bootstrap's saved plans: objects under bootstrap/ in the plans bucket, nothing else there.
  boot_plans_condition = "resource.name.startsWith('projects/_/buckets/${google_storage_bucket.tf_plans.name}/objects/bootstrap/')"

  # The main root's runtime accounts the apply account acts as (the bootstrap's tf_apply_acts_as), by the names the
  # main root gives them: tf_boot sets IAM on these five accounts and no other.
  runtime_accounts = {
    for k, id in {
      runtime          = "${var.service}-run"
      ingest           = "${var.service}-ingest"
      ingest_scheduler = "${var.service}-ingest-sched"
      usage            = "${var.service}-usage"
      admin            = "${var.service}-admin-run"
    } : k => "projects/${var.project_id}/serviceAccounts/${id}@${var.project_id}.iam.gserviceaccount.com"
  }
  # The buckets whose IAM the bootstrap sets (staging, the admin's two), keyed by plain words.
  granted_buckets = {
    staging         = "${var.project_id}-ingest-staging"
    admin_state     = "${var.project_id}-admin-state"
    admin_snapshots = "${var.project_id}-admin-snapshots"
  }

  # The project roles the bootstrap grants (src/terraform/bootstrap/iam.tf), and only these: tf_boot's project IAM
  # condition. A new predefined project role for the pipeline is a genesis change; new permissions go into one of the
  # bootstrap's custom roles, whose changes the bootstrap guard reads.
  bootstrap_project_roles = concat(
    [
      "roles/browser",
      "roles/serviceusage.serviceUsageConsumer",
      "roles/serviceusage.serviceUsageAdmin",
      "roles/iam.workloadIdentityPoolViewer",
      "roles/iam.serviceAccountViewer",
      "roles/iam.securityReviewer",
      "roles/run.viewer",
      "roles/run.admin",
      "roles/secretmanager.viewer",
      "roles/compute.networkViewer",
      "roles/compute.networkAdmin",
      "roles/cloudscheduler.viewer",
      "roles/cloudscheduler.admin",
      "roles/monitoring.viewer",
      "roles/monitoring.alertPolicyEditor",
      "roles/monitoring.notificationChannelEditor",
      "roles/monitoring.uptimeCheckConfigEditor",
      "roles/cloudsql.client",
      "roles/cloudsql.instanceUser",
    ],
    [for id in ["tfPlanLogExclusions", "tfPlanCloudSql", "tfPlanBudgetReader", "tfApplyServiceAccounts",
    "tfApplySecrets", "tfApplyLogExclusions", "tfApplyCloudSql"] : "projects/${var.project_id}/roles/${id}"],
  )
}

# --- State: each root's own prefix ----------------------------------------------------------------------------------

resource "google_storage_bucket_iam_member" "tf_plan_state" {
  bucket = var.state_bucket
  role   = "roles/storage.objectViewer" # read the main root's state; plans run with -lock=false
  member = local.plan_member
  condition {
    title      = "main-root-state-only"
    expression = local.state_condition
  }
}

resource "google_storage_bucket_iam_member" "tf_apply_state" {
  bucket = var.state_bucket
  role   = "roles/storage.objectAdmin" # read and write the main root's state and its lock
  member = local.apply_member
  condition {
    title      = "main-root-state-only"
    expression = local.state_condition
  }
}

resource "google_storage_bucket_iam_member" "tf_boot_plan_state" {
  bucket = var.state_bucket
  role   = "roles/storage.objectViewer" # read the bootstrap's state; its plans run with -lock=false -refresh=false
  member = local.boot_plan_member
  condition {
    title      = "bootstrap-state-only"
    expression = local.boot_state_condition
  }
}

resource "google_storage_bucket_iam_member" "tf_boot_state" {
  bucket = var.state_bucket
  role   = "roles/storage.objectAdmin" # read and write the bootstrap's state and its lock
  member = local.boot_member
  condition {
    title      = "bootstrap-state-only"
    expression = local.boot_state_condition
  }
}

# --- Saved plans ------------------------------------------------------------------------------------------------------

# Read the saved plan it was approved for (by name and generation), and delete it after the apply. Not list or write.
resource "google_project_iam_custom_role" "tf_plan_object" {
  role_id     = "tfApplyPlanObject"
  title       = "Terraform apply: read and delete a saved plan"
  permissions = ["storage.objects.delete", "storage.objects.get"]
}

resource "google_storage_bucket_iam_member" "tf_plan_plans" {
  bucket = google_storage_bucket.tf_plans.name
  role   = "roles/storage.objectCreator" # write a saved plan once; cannot read, list or overwrite one
  member = local.plan_member
}

resource "google_storage_bucket_iam_member" "tf_apply_plans" {
  bucket = google_storage_bucket.tf_plans.name
  role   = google_project_iam_custom_role.tf_plan_object.id
  member = local.apply_member
}

resource "google_storage_bucket_iam_member" "tf_boot_plan_plans" {
  bucket = google_storage_bucket.tf_plans.name
  role   = "roles/storage.objectCreator"
  member = local.boot_plan_member
  condition {
    title      = "bootstrap-plans-only"
    expression = local.boot_plans_condition
  }
}

resource "google_storage_bucket_iam_member" "tf_boot_plans" {
  bucket = google_storage_bucket.tf_plans.name
  role   = google_project_iam_custom_role.tf_plan_object.id
  member = local.boot_member
  condition {
    title      = "bootstrap-plans-only"
    expression = local.boot_plans_condition
  }
}

# --- The apply account's billing grant: only a billing administrator can make it ------------------------------------

resource "google_billing_account_iam_member" "tf_apply" {
  billing_account_id = var.billing_account
  role               = "roles/billing.costsManager" # the monthly budget; no billing IAM, no payments
  member             = local.apply_member
}

# --- tf_boot: the bootstrap's grants, and nothing that changes an identity ------------------------------------------

# Plain keys: the plan guard prints only addresses whose keys are plain words.
resource "google_project_iam_member" "tf_boot" {
  for_each = {
    browser           = "roles/browser"              # resourcemanager.projects.get
    role_admin        = "roles/iam.roleAdmin"        # the bootstrap's custom roles
    security_reviewer = "roles/iam.securityReviewer" # read IAM policies (the refresh, and the drift plan before the apply)
  }
  project = var.project_id
  role    = each.value
  member  = local.boot_member
}

# Set project IAM, but only bindings of the bootstrap's roles: Google's documented way to delegate role grants
# (IAM Conditions, "modifiedGrantsByRole"). Removing or adding a binding of any other role, this one's included, is
# denied, so tf_boot can neither widen its own project roles nor grant owner, editor or an IAM admin role.
resource "google_project_iam_member" "tf_boot_project_iam" {
  project = var.project_id
  role    = "roles/resourcemanager.projectIamAdmin"
  member  = local.boot_member
  condition {
    title       = "bootstrap-roles-only"
    description = "Grants and removals of the roles src/terraform/bootstrap grants, nothing else."
    expression  = "api.getAttribute('iam.googleapis.com/modifiedGrantsByRole', []).hasOnly([${join(", ", [for r in local.bootstrap_project_roles : "'${r}'"])}])"
  }
}

# Read and set the IAM policy of one resource, granted on each resource the bootstrap sets IAM on: never project-wide.
resource "google_project_iam_custom_role" "tf_boot_resource_iam" {
  role_id = "tfBootstrapResourceIam"
  title   = "Bootstrap apply: IAM on the resources the bootstrap grants on"
  permissions = [
    "artifactregistry.repositories.getIamPolicy",
    "artifactregistry.repositories.setIamPolicy",
    "iam.serviceAccounts.getIamPolicy",
    "iam.serviceAccounts.setIamPolicy",
    "storage.buckets.getIamPolicy",
    "storage.buckets.setIamPolicy",
  ]
}

resource "google_artifact_registry_repository_iam_member" "tf_boot" {
  project    = var.project_id
  location   = var.region
  repository = "projects/${var.project_id}/locations/${var.region}/repositories/${var.service}"
  role       = google_project_iam_custom_role.tf_boot_resource_iam.id
  member     = local.boot_member
}

resource "google_storage_bucket_iam_member" "tf_boot" {
  for_each = local.granted_buckets
  bucket   = each.value
  role     = google_project_iam_custom_role.tf_boot_resource_iam.id
  member   = local.boot_member
}

resource "google_service_account_iam_member" "tf_boot" {
  for_each           = local.runtime_accounts
  service_account_id = each.value
  role               = google_project_iam_custom_role.tf_boot_resource_iam.id
  member             = local.boot_member
}
