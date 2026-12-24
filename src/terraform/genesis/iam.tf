# What no pipeline account may change: the four accounts' state and saved-plans access, every custom role's
# definition, whom the apply account may act as (the main root's five runtime accounts), and (the apply account) the
# billing grant. Which roles tf_plan and tf_apply hold is the bootstrap root's (src/terraform/bootstrap/iam.tf),
# applied through bootstrap-apply.yml; what tf_boot may do is here.
#
# tf_boot, the bootstrap's apply account, grants roles and nothing else:
#   - project IAM, only for the roles the bootstrap grants (roles/resourcemanager.projectIamAdmin under three IAM
#     conditions on iam.googleapis.com/modifiedGrantsByRole, 10 roles at most each: a grant or removal of any other
#     role is denied, projectIamAdmin's own included);
#   - IAM on the image repository, the staging bucket and the admin's two buckets (tfBootstrapResourceIam, granted on
#     each, never project-wide);
#   - its own state (registry-coffee-bootstrap/) and its saved plans (bootstrap/ in the plans bucket).
# It holds no iam.roles.* permission, so it can't create, edit or delete any custom role and so can't widen a role it
# grants; no permission on a workload identity pool or provider, a service account (its creation, keys or IAM: so it
# can't change who may act as or impersonate any account), the state or plans bucket's IAM, or the billing account.
# What it can do, and only the bootstrap guard and the approval stop: grant one of the listed roles to any principal,
# itself included, and any role on the image repository and the three data buckets to any principal (the guard allows
# only this project's plan, apply and admin accounts). So its reach is at most the apply account's (tfApplySecrets,
# and through it secret values, and the Cloud SQL login roles among them), not the owner's. tests/test_genesis.py
# checks this boundary.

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
  # The main root's saved plans: anything in the plans bucket but those two prefixes.
  plan_plans_condition = "!resource.name.startsWith('projects/_/buckets/${google_storage_bucket.tf_plans.name}/objects/bootstrap/') && !resource.name.startsWith('projects/_/buckets/${google_storage_bucket.tf_plans.name}/objects/genesis/')"

  # The main root's runtime accounts the apply account acts as (tf_apply_acts_as, below), by the names the main root
  # gives them. Only genesis sets IAM on them.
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
  # conditions, one binding per group. Google allows at most 10 roles in one modifiedGrantsByRole hasOnly() list, all
  # string constants, and says not to combine several hasOnly() in one condition ("Set limits on granting roles",
  # https://cloud.google.com/iam/docs/setting-limits-on-granting-roles): so three bindings, each with its own list.
  # Each google_project_iam_member changes one role per request, so one binding's list always covers it.
  # The custom roles here are genesis's own (below): tf_boot can grant them but never edit them, so it can't widen a
  # role it grants. A new project role for the pipeline is a genesis change; tests/test_genesis.py pins both the
  # union (exactly the bootstrap's project roles) and the limit.
  bootstrap_project_roles = {
    reads = [
      "roles/browser",
      "roles/serviceusage.serviceUsageConsumer",
      "roles/iam.workloadIdentityPoolViewer",
      "roles/iam.serviceAccountViewer",
      "roles/iam.securityReviewer",
      "roles/run.viewer",
      "roles/secretmanager.viewer",
      "roles/compute.networkViewer",
      "roles/cloudscheduler.viewer",
      "roles/monitoring.viewer",
    ]
    writes = [
      "roles/serviceusage.serviceUsageAdmin",
      "roles/run.admin",
      "roles/compute.networkAdmin",
      "roles/cloudscheduler.admin",
      "roles/monitoring.alertPolicyEditor",
      "roles/monitoring.notificationChannelEditor",
      "roles/monitoring.uptimeCheckConfigEditor",
      "roles/cloudsql.client",
      "roles/cloudsql.instanceUser",
    ]
    custom = [
      "projects/${var.project_id}/roles/tfPlanLogExclusions",
      "projects/${var.project_id}/roles/tfPlanCloudSql",
      "projects/${var.project_id}/roles/tfPlanBudgetReader",
      "projects/${var.project_id}/roles/tfApplyServiceAccounts",
      "projects/${var.project_id}/roles/tfApplySecrets",
      "projects/${var.project_id}/roles/tfApplyLogExclusions",
      "projects/${var.project_id}/roles/tfApplyCloudSql",
    ]
  }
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
  # Not under the bootstrap's or genesis's prefixes: the plan account is reachable from pull requests. Adding this
  # condition replaces the grant once, at genesis (a condition can't change in place). A conditioned grant is a
  # separate binding, so the new one is made before the old one goes: no gap in access, and a run stopped between the
  # two resumes by deleting the old one.
  condition {
    title      = "main-root-plans-only"
    expression = local.plan_plans_condition
  }
  lifecycle {
    create_before_destroy = true
  }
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
  for_each = local.bootstrap_project_roles
  project  = var.project_id
  role     = "roles/resourcemanager.projectIamAdmin"
  member   = local.boot_member
  condition {
    title       = "bootstrap-roles-${each.key}"
    description = "Grants and removals of these roles src/terraform/bootstrap grants, nothing else."
    expression  = "api.getAttribute('iam.googleapis.com/modifiedGrantsByRole', []).hasOnly([${join(", ", [for r in each.value : "'${r}'"])}])"
  }
}

# Read and set the IAM policy of one resource, granted on each resource the bootstrap sets IAM on: never project-wide.
resource "google_project_iam_custom_role" "tf_boot_resource_iam" {
  role_id = "tfBootstrapResourceIam"
  title   = "Bootstrap apply: IAM on the resources the bootstrap grants on"
  permissions = [
    "artifactregistry.repositories.getIamPolicy",
    "artifactregistry.repositories.setIamPolicy",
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

# --- The apply account acts as the main root's five runtime accounts: who may act as whom is genesis's -------------

# actAs: the service runs as the runtime account, the jobs as the ingest account, the schedule calls them as the
# scheduler account, the usage collector as its own, the admin's service as the admin's (once admin_enabled is on: here
# now, so turning it on needs no second genesis). No other account, and never IAM on any account: deploy.tf's two
# account bindings (who may act as the deploy account, and the deploy account acting as the runtime one) stay changes
# by hand, and the guard refuses them.
resource "google_service_account_iam_member" "tf_apply_acts_as" {
  for_each           = toset(["runtime", "ingest", "ingest_scheduler", "usage", "admin"])
  service_account_id = local.runtime_accounts[each.value]
  role               = "roles/iam.serviceAccountUser"
  member             = local.apply_member
}

# The deploy account acts as the admin's account: deploy.yml's deploy-admin puts the app's image on the admin's service,
# which runs as it. That service and account only; its Cloud Run Developer on the service is the main root's (admin.tf).
resource "google_service_account_iam_member" "deploy_acts_as_admin" {
  service_account_id = local.runtime_accounts["admin"]
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${var.service}-deploy@${var.project_id}.iam.gserviceaccount.com"
}

# --- Every custom role the pipeline holds is defined here, never in the bootstrap -----------------------------------
# Whoever may edit a role may widen every grant of it: adding resourcemanager.projects.setIamPolicy to a role the apply
# account holds would make it owner-equivalent with no new grant (Google, "Set limits on granting roles", caveats).
# So no pipeline account holds iam.roles.*: the bootstrap only grants these by id, and a change to one is a genesis
# change. Their definitions are the bootstrap's, verbatim (genesis adopts the ones that exist: imports.tf).

# Read the staging bucket's settings (lifecycle, access mode). Not its objects: those are raw ingestion data.
resource "google_project_iam_custom_role" "tf_bucket_reader" {
  role_id     = "tfPlanBucketReader"
  title       = "Terraform plan: read a bucket's settings"
  permissions = ["storage.buckets.get"]
}

# Change the staging bucket's settings and IAM (lifecycle rule, the ingest account's objectUser), never its objects.
resource "google_project_iam_custom_role" "tf_bucket_admin" {
  role_id     = "tfApplyBucketAdmin"
  title       = "Terraform apply: a bucket's settings and IAM"
  permissions = ["storage.buckets.get", "storage.buckets.getIamPolicy", "storage.buckets.setIamPolicy", "storage.buckets.update"]
}

# Create and update the main root's service accounts. Not delete (the guard refuses deletes; that is a change by
# hand), not setIamPolicy (project-wide it would reach these two accounts' own bindings), not keys.
resource "google_project_iam_custom_role" "tf_service_accounts" {
  role_id     = "tfApplyServiceAccounts"
  title       = "Terraform apply: create and update service accounts"
  permissions = ["iam.serviceAccounts.create", "iam.serviceAccounts.get", "iam.serviceAccounts.list", "iam.serviceAccounts.update"]
}

# The image repository's settings and IAM (cleanup policies, the deploy account's writer role), on that repository
# only: not roles/artifactregistry.admin, which can also delete images, the pinned one included.
# And read its images: Cloud Run resolves a job's or the usage service's image as the account that deploys it, so
# without downloadArtifacts every google_cloud_run_v2_job update failed with Docker-GetManifest permission_denied.
# Cloud Run's "Create jobs" page (Required roles) asks the deployer for Artifact Registry Reader on the image's
# repository, so this holds the read permissions roles/artifactregistry.reader has at repository scope (IAM roles
# reference, Artifact Registry). Left out: its project-level ones (locations, projectconfigs, projectsettings,
# resourcemanager.projects), repositories.list (checked on the location, the repositories.list method's reference
# says, so no effect granted here), exportArtifacts (copies images out), and the Maven, npm and Python reads (a Docker
# repository). No upload, tag, delete or other write permission; update and setIamPolicy are its settings and IAM.
resource "google_project_iam_custom_role" "tf_repository" {
  role_id = "tfApplyRepository"
  title   = "Terraform apply: a repository's settings and IAM, read images"
  permissions = [
    "artifactregistry.attachments.get",
    "artifactregistry.attachments.list",
    "artifactregistry.dockerimages.get",
    "artifactregistry.dockerimages.list",
    "artifactregistry.files.download",
    "artifactregistry.files.get",
    "artifactregistry.files.list",
    "artifactregistry.packages.get",
    "artifactregistry.packages.list",
    "artifactregistry.repositories.downloadArtifacts",
    "artifactregistry.repositories.get",
    "artifactregistry.repositories.getIamPolicy",
    "artifactregistry.repositories.listEffectiveTags",
    "artifactregistry.repositories.listTagBindings",
    "artifactregistry.repositories.readViaVirtualRepository",
    "artifactregistry.repositories.setIamPolicy",
    "artifactregistry.repositories.update",
    "artifactregistry.rules.get",
    "artifactregistry.rules.list",
    "artifactregistry.tags.get",
    "artifactregistry.tags.list",
    "artifactregistry.versions.get",
    "artifactregistry.versions.list",
  ]
}

# Create the empty secrets and set who may read them. Not secretmanager.versions.access (roles/secretmanager.admin
# has it): the account never reads a value, and Terraform never holds one.
resource "google_project_iam_custom_role" "tf_secrets" {
  role_id = "tfApplySecrets"
  title   = "Terraform apply: secrets' metadata and IAM, no values"
  permissions = [
    "secretmanager.secrets.create",
    "secretmanager.secrets.get",
    "secretmanager.secrets.getIamPolicy",
    "secretmanager.secrets.list",
    "secretmanager.secrets.setIamPolicy",
    "secretmanager.secrets.update",
  ]
}

# The usage collector's request-log exclusion (usage.tf), and the Logging notification rule under each log-based
# alert policy (condition_matched_log: alerts.tf, usage.tf). Creating one calls Monitoring's CreateAlertPolicy, which
# needs logging.notificationRules.create on the project as well ("Configure log-based alerting policies"; Logging's
# access-control page, "Permissions for log-based alerting policies"); without it usage_dropped failed with
# "Permission 'logging.notificationRules.create' denied". update for a changed filter, get and list to read the rule
# back. Not roles/logging.configWriter, which can also write sinks (export every log anywhere) and buckets: exclusions
# and notification rules only, and no delete of either (the guard refuses deletes; that is by hand). Residual risk,
# which the approval covers: with alertPolicyEditor and notificationChannelEditor this does let an approved apply
# create a log-based alert whose label extractors or documentation copy fields of matching log entries into a
# notification, on a channel it creates (a webhook, say). The guard checks neither channel types nor extractors;
# RUNNING.md, "What an approved apply can do", says what to read before approving. The role id stays (changing it
# would replace the role and its grant); the title says what it covers now.
resource "google_project_iam_custom_role" "tf_log_exclusions" {
  role_id = "tfApplyLogExclusions"
  title   = "Terraform apply: log exclusions and log-based alerts' rules"
  permissions = [
    "logging.exclusions.create",
    "logging.exclusions.get",
    "logging.exclusions.list",
    "logging.exclusions.update",
    "logging.notificationRules.create",
    "logging.notificationRules.get",
    "logging.notificationRules.list",
    "logging.notificationRules.update",
  ]
}

# The admin's Cloud SQL instance, database and IAM user (admin_control.tf) exist already: update them, create the
# database and user if they aren't in the state, and read all three for the apply job's drift plan. Exactly the calls
# hashicorp/google 6.50.0 makes for those three types (instances.get also covers waiting on an operation; the user is
# read through users.list), mapped to permissions by Cloud SQL's "IAM permissions" table. Not instances.create (the
# instance exists), no delete, export, import, clone, connect, login or executeSql. Project-wide: Cloud SQL's IAM
# Conditions don't support cloudsql.databases.* or cloudsql.users.* ("IAM Conditions", Limitations), and the project
# has one instance.
resource "google_project_iam_custom_role" "tf_cloud_sql" {
  role_id = "tfApplyCloudSql"
  title   = "Terraform apply: update Cloud SQL instances, databases and users"
  permissions = [
    "cloudsql.databases.create",
    "cloudsql.databases.get",
    "cloudsql.databases.update",
    "cloudsql.instances.get",
    "cloudsql.instances.update",
    "cloudsql.users.create",
    "cloudsql.users.list",
    "cloudsql.users.update",
  ]
}

# Read the same three for a plan: the refresh calls only these. Not roles/cloudsql.viewer, which also holds
# cloudsql.backupRuns.export.
resource "google_project_iam_custom_role" "tf_cloud_sql_reader" {
  role_id     = "tfPlanCloudSql"
  title       = "Terraform plan: read Cloud SQL instances, databases and users"
  permissions = ["cloudsql.databases.get", "cloudsql.instances.get", "cloudsql.users.list"]
}

resource "google_project_iam_custom_role" "tf_log_exclusions_reader" {
  role_id     = "tfPlanLogExclusions"
  title       = "Terraform plan: read log exclusions"
  permissions = ["logging.exclusions.get", "logging.exclusions.list"]
}

# The monthly budget, read through the project: Google's budget docs give this project-scoped pair for a budget
# limited to one project, without any billing-account role (billing.viewer would show every project's costs). If the
# Budget API refuses it, the first plan fails closed with a 403, and billing.viewer on the account is the fallback.
resource "google_project_iam_custom_role" "tf_budget_reader" {
  role_id     = "tfPlanBudgetReader"
  title       = "Terraform plan: this project's budgets"
  permissions = ["billing.resourcebudgets.read", "resourcemanager.projects.get"]
}
