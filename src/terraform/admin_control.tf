# The admin's actions (docs/admin/README.md, docs/design/admin-registry.md §2-3, §5.3): its control-plane database,
# the snapshot bucket drafts are built from, and the right to start the named pipeline jobs. The admin's service
# account (admin.tf) gets, beyond what admin.tf gives it:
#   - while the control plane is on (module "admin_control" below, off in ci.tfvars for now): an IAM database user on its Cloud
#     SQL instance (no password anywhere), and create and read, never overwrite or delete, on the snapshot bucket;
#   - on each job in local.admin_jobs only: run it with argument overrides, cancel, and read its executions.
# Nothing here grants it the lake (a Hugging Face dataset, written only by the jobs), the staging bucket, any other
# job, job updates, IAM or Terraform: infra stays on the CLI.

locals {
  # The jobs the admin may start (admin/jobs.py JOB_NAMES; tests/test_admin_terraform.py checks the two agree).
  admin_jobs = toset([
    "crawl-shopify", "crawl-squarespace", "crawl-woocommerce", "crawl-square-online", "crawl-generic",
    "crawl-retry", "fetch-health", "merge", "enrich-week", "build", "publish", "pull",
  ])
  # The two roles the admin gets on each of them, keyed by a plain word (the plan guard prints the keys).
  admin_job_roles = { executor = "roles/run.jobsExecutorWithOverrides", viewer = "roles/run.viewer" }
}

resource "google_project_service" "admin_sqladmin" {
  service            = "sqladmin.googleapis.com"
  disable_on_destroy = false
}

# The control plane (modules/admin_control): the Cloud SQL instance, its database and IAM user, the sign-in state
# bucket, the snapshot bucket, and the object grants on both. Once on (var.admin_control_plane, set in ci.tfvars), they
# are adopted by the import blocks below rather than created:
# - The owner's break-glass apply of 2026-12-11 made the instance and both buckets. GitHub's plan and apply accounts
#   held no Cloud SQL permission and no role on those buckets, so refreshing them failed every plan with a 403, and
#   #291 took them out of the state with the removed blocks below (forgotten, never destroyed; the plan guard allows
#   exactly those forgets, FORGET_ALLOWED in scripts/tf_plan_guard.py). They stayed live in GCP as they were.
# - The reads and writes they need are granted outside this root, which never writes project IAM:
#     genesis (src/terraform/genesis/iam.tf, bootstrap-genesis.yml): the custom roles tfPlanCloudSql
#       (instances.get, databases.get, users.list) and tfApplyCloudSql (those, plus instances.update,
#       databases.create/update, users.create/update), and the apply account's actAs on the admin's account;
#     the bootstrap (src/terraform/bootstrap/iam.tf, bootstrap-apply.yml): those two roles to the plan and apply
#       accounts, and tfPlanBucketReader and tfApplyBucketAdmin on both buckets.
#   So this root's plan reads them only after genesis and the bootstrap's apply have run (docs/admin/README.md,
#   "Deploying"), and the switch goes on only then, in a PR of its own: before that, every plan would fail with the
#   same 403.
# - Each import block below adopts one live object at its module address, ids as the google provider's import docs
#   give them. A plan imports each unchanged, or with an in-place update at most: the plan guard refuses any delete
#   or replace, so a setting that would force a new instance or bucket stops the plan instead. The database and IAM
#   user were never in the state (#291's plan forgot the instance, both buckets and the five grants only): if either
#   doesn't exist live, the plan would fail with "Cannot import non-existent remote object". The genesis run's summary
#   says whether each exists; the switch's PR drops the import block of one that doesn't (it is then created). The removed blocks stay: they match nothing in the state once the forgets of #291
#   are applied, and forget, never destroy, any root address still there.
# - Each block is for_each over the switch, so a plan with it off (terraform test, a local plan without ci.tfvars)
#   imports nothing into a module that isn't there.
module "admin_control" {
  source = "./modules/admin_control"
  count  = var.admin_control_plane ? 1 : 0

  project_id   = var.project_id
  region       = var.region
  service      = var.service
  admin_email  = google_service_account.admin.email
  ingest_email = google_service_account.ingest.email

  depends_on = [google_project_service.admin_sqladmin, google_project_service.admin_storage]
}

# --- Adopt the live control plane (see above). <p> is var.project_id, <s> var.service. ------------------------------

locals {
  admin_control_import  = var.admin_control_plane ? toset(["on"]) : toset([])
  admin_import_instance = "${var.service}-admin"
  admin_import_account  = "${var.service}-admin-run@${var.project_id}.iam.gserviceaccount.com"
  admin_import_ingest   = "${var.service}-ingest@${var.project_id}.iam.gserviceaccount.com"
  admin_import_buckets  = { state = "${var.project_id}-admin-state", snapshots = "${var.project_id}-admin-snapshots" }
}

# projects/<p>/instances/<s>-admin
import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_sql_database_instance.admin
  id       = "projects/${var.project_id}/instances/${local.admin_import_instance}"
}

# projects/<p>/instances/<s>-admin/databases/admin
import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_sql_database.admin
  id       = "projects/${var.project_id}/instances/${local.admin_import_instance}/databases/admin"
}

# <p>/<s>-admin/<s>-admin-run@<p>.iam: an IAM user has no host, and its name is the account's email without
# ".gserviceaccount.com" (the module's local.admin_db_user).
import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_sql_user.admin
  id       = "${var.project_id}/${local.admin_import_instance}/${trimsuffix(local.admin_import_account, ".gserviceaccount.com")}"
}

# <p>-admin-state and <p>-admin-snapshots, by name.
import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_storage_bucket.admin_state
  id       = local.admin_import_buckets.state
}

import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_storage_bucket.admin_snapshots
  id       = local.admin_import_buckets.snapshots
}

# The five object grants: "b/<bucket> <role> serviceAccount:<email>".
import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_storage_bucket_iam_member.admin_state["creator"]
  id       = "b/${local.admin_import_buckets.state} roles/storage.objectCreator serviceAccount:${local.admin_import_account}"
}

import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_storage_bucket_iam_member.admin_state["viewer"]
  id       = "b/${local.admin_import_buckets.state} roles/storage.objectViewer serviceAccount:${local.admin_import_account}"
}

import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_storage_bucket_iam_member.admin_snapshots["creator"]
  id       = "b/${local.admin_import_buckets.snapshots} roles/storage.objectCreator serviceAccount:${local.admin_import_account}"
}

import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_storage_bucket_iam_member.admin_snapshots["viewer"]
  id       = "b/${local.admin_import_buckets.snapshots} roles/storage.objectViewer serviceAccount:${local.admin_import_account}"
}

import {
  for_each = local.admin_control_import
  to       = module.admin_control[0].google_storage_bucket_iam_member.ingest_snapshots
  id       = "b/${local.admin_import_buckets.snapshots} roles/storage.objectViewer serviceAccount:${local.admin_import_ingest}"
}

# The control plane's addresses before the module, forgotten (never destroyed), whichever of them are in the state.
removed {
  from = google_sql_database_instance.admin
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_sql_database.admin
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_sql_user.admin
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket.admin_state
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket_iam_member.admin_state
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket.admin_snapshots
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket_iam_member.admin_snapshots
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket_iam_member.ingest_snapshots
  lifecycle {
    destroy = false
  }
}

# Start the named jobs with argument overrides and cancel their executions (jobsExecutorWithOverrides: run.jobs.run,
# run.jobs.runWithOverrides, run.executions.cancel), and read them and their executions for the Jobs page's status
# (run.viewer: it has no run, update or IAM permission). Both on each job, never on the project.
resource "google_cloud_run_v2_job_iam_member" "admin" {
  # Keys "<job>-executor" and "<job>-viewer": plain words, which the plan guard can print.
  for_each = {
    for pair in setproduct(sort(local.admin_jobs), keys(local.admin_job_roles)) :
    "${pair[0]}-${pair[1]}" => { job = pair[0], role = local.admin_job_roles[pair[1]] }
  }
  name     = google_cloud_run_v2_job.ingest[each.value.job].name
  location = var.region
  role     = each.value.role
  member   = "serviceAccount:${google_service_account.admin.email}"
}

# An email on every admin write: a job started or cancelled, a decision or undo, a draft, Publish, Roll back,
# Discard (admin/writes.py logs event admin_write for each). None should surprise.
# It names the service, so it waits for admin_enabled with it (admin.tf).
resource "google_monitoring_alert_policy" "admin_writes" {
  count = local.admin_count

  display_name = "admin.registry.coffee: a write"
  combiner     = "OR"
  conditions {
    display_name = "admin_write logged"
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"cloud_run_revision\"",
        "resource.labels.service_name=\"${local.admin_service}\"",
        "jsonPayload.event=\"admin_write\"",
      ])
    }
  }
  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }
  notification_channels = [google_monitoring_notification_channel.owner.id]
}

output "admin_db_instance" {
  description = "The control plane's Cloud SQL instance connection name (ADMIN_DB_INSTANCE)."
  value       = one(module.admin_control[*].db_instance) # null while admin_control_plane is off
}

output "admin_db_user" {
  description = "The admin's IAM database user: grant it CREATE on the admin database once (docs/admin/README.md)."
  value       = one(module.admin_control[*].db_user)
}

output "admin_snapshots_bucket" {
  description = "Where the admin writes drafts' decisions snapshots; the build job mounts it read-only."
  value       = one(module.admin_control[*].snapshots_bucket)
}
