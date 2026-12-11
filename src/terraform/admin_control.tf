# The admin's actions (docs/admin/README.md, docs/design/admin-registry.md §2-3, §5.3): its control-plane database,
# the snapshot bucket drafts are built from, and the right to start the named pipeline jobs. The admin's service
# account (admin.tf) gets, beyond what admin.tf gives it:
#   - while the control plane is on (module "admin_control" below, off for now): an IAM database user on its Cloud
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
# bucket, the snapshot bucket, and the object grants on both. Off (var.admin_control_plane, default false), and so
# not managed by Terraform:
# - The owner's break-glass apply of 2026-12-11 made the instance and both buckets. GitHub's plan and apply accounts
#   hold no Cloud SQL permission and no role on those buckets, so refreshing them failed every plan with a 403
#   (storage.buckets.get on each bucket; the instance's read), and the owner has ruled out another bootstrap apply.
# - The removed blocks below take those addresses out of the state without a read: from Terraform 1.9.3
#   (hashicorp/terraform#35458; provider.tf requires it) a forget is planned without refreshing the object and
#   applied as a state edit, and the plan guard allows exactly these forgets, never one moved in from another address
#   (FORGET_ALLOWED in scripts/tf_plan_guard.py). The objects, and the grants on them, stay in GCP as they are;
#   nothing is deleted.
# - So while it is off, these stay live and unmanaged (no plan shows them): the instance, both buckets, and five
#   bucket grants, the admin account's objectCreator and objectViewer on <p>-admin-state and on <p>-admin-snapshots,
#   and the ingest account's objectViewer on <p>-admin-snapshots. They are harmless with no admin service, but if
#   the control plane stays off for long, revoke the grants by hand or import them when it is turned back on.
# - Turning it back on is one PR, once the bootstrap grants the plan and apply accounts these objects' reads and
#   writes (Cloud SQL instances.get/update, databases.get/create/update, users.list/create/update; the two buckets'
#   tfPlanBucketReader and tfApplyBucketAdmin) and the apply account actAs on the admin's account: set
#   admin_control_plane = true in ci.tfvars and add an import block for each live object, so the plan adopts them
#   instead of creating them (ids as the provider's import docs give them, <p> the project):
#     module.admin_control[0].google_sql_database_instance.admin          projects/<p>/instances/registry-coffee-admin
#     module.admin_control[0].google_sql_database.admin  projects/<p>/instances/registry-coffee-admin/databases/admin
#     module.admin_control[0].google_sql_user.admin      <p>/registry-coffee-admin/registry-coffee-admin-run@<p>.iam
#     module.admin_control[0].google_storage_bucket.admin_state           <p>-admin-state
#     module.admin_control[0].google_storage_bucket.admin_snapshots       <p>-admin-snapshots
#   and the five bucket grants, live and unmanaged (each id "b/<bucket> <role> serviceAccount:<email>"):
#     module.admin_control[0].google_storage_bucket_iam_member.admin_state["creator"]       roles/storage.objectCreator
#     module.admin_control[0].google_storage_bucket_iam_member.admin_state["viewer"]        roles/storage.objectViewer
#       (both on <p>-admin-state, to registry-coffee-admin-run@<p>.iam.gserviceaccount.com)
#     module.admin_control[0].google_storage_bucket_iam_member.admin_snapshots["creator"]   roles/storage.objectCreator
#     module.admin_control[0].google_storage_bucket_iam_member.admin_snapshots["viewer"]    roles/storage.objectViewer
#       (both on <p>-admin-snapshots, to registry-coffee-admin-run@<p>.iam.gserviceaccount.com)
#     module.admin_control[0].google_storage_bucket_iam_member.ingest_snapshots             roles/storage.objectViewer
#       (on <p>-admin-snapshots, to registry-coffee-ingest@<p>.iam.gserviceaccount.com)
#   The first plan without them (#291's) forgot the instance, both buckets and these five grants; the database and
#   IAM user were never in the state, so they are imported only if they exist live, and otherwise created. The
#   removed blocks below stay (they then match nothing in the state).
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
