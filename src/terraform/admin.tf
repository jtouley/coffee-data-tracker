# admin.registry.coffee: the owner's command center (docs/admin/README.md, docs/design/admin-registry.md §5.3).
# The app's image, run as its own service, under its own service account. That account holds only:
#   - read access to its three secrets (values are never in Terraform or its state; admin-secrets.yml adds them);
#   - create and read, never overwrite or delete, on the bucket that keeps its sign-in state (passkeys, sessions,
#     recovery codes, the spent enrollment record), so the one-shot records it writes can't be rewritten by it: that
#     bucket is the control plane's (admin_control.tf, modules/admin_control);
#   - nothing on the lake in GCP: the lake is a Hugging Face dataset, read with ADMIN_HF_TOKEN, which holds
#     the repository's HF_TOKEN (admin-secrets.yml; the owner's choice). That token can write the owner's datasets,
#     so whoever took over the admin could too: the code only reads, and nothing in GCP limits it;
#   - and, for its writes (admin_control.tf): its Cloud SQL database, the snapshot bucket, and starting the named
#     pipeline jobs, which alone write the lake.
# Sign-in is in code (passkeys), as for the app, so the service itself is public. Every route but /health and the
# sign-in routes needs a session, and the service answers 503 to everything when its settings are incomplete.
#
# One switch, in ci.tfvars and off by default (docs/admin/README.md, "Deploying"):
# - admin_enabled: the service, its public invoker, its domain mapping and its alerts. The service mounts each of
#   its three secrets at version latest, and Cloud Run refuses a revision whose secret has no version: with the
#   switch off, an apply makes only the account, the empty secrets and their grants, and the job grants
#   (admin_control.tf), which need no secret value. admin-secrets.yml adds the three values, then a PR turns the
#   switch on.
# - It needs admin_control_plane on as well (the service's precondition): the service's database, buckets and their
#   grants are the control plane's.

locals {
  admin_service = "${var.service}-admin"
  admin_count   = var.admin_enabled ? 1 : 0

  # Secret Manager id => the environment variable the admin reads it as.
  admin_secrets = {
    ADMIN_SESSION_SECRET = "ADMIN_SESSION_SECRET" # 32+ random characters: signs the session cookie
    ADMIN_ENROLL_TOKEN   = "ADMIN_ENROLL_TOKEN"   # 32+ random characters: enrolls the first passkey, once
    ADMIN_HF_TOKEN       = "HF_TOKEN"             # the repository's HF_TOKEN: reads the lake
  }
  # What admin-secrets.yml's account holds on each of them (below).
  admin_secrets_writer_roles = {
    add_version = "roles/secretmanager.secretVersionAdder"
    metadata    = "roles/secretmanager.viewer"
  }
}

resource "google_project_service" "admin_storage" {
  service            = "storage.googleapis.com"
  disable_on_destroy = false
}

resource "google_service_account" "admin" {
  account_id   = "${var.service}-admin-run"
  display_name = "admin.registry.coffee (runtime)"
}

resource "google_secret_manager_secret" "admin" {
  for_each  = local.admin_secrets
  secret_id = each.key
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "admin" {
  for_each  = google_secret_manager_secret.admin
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.admin.email}"
}

# Who fills those three secrets: .github/workflows/admin-secrets.yml, on main, by hand, signed in as
# registry-coffee-admin-secrets (the genesis root makes that account and its sign-in: genesis/admin_secrets.tf). On
# each of these three secrets only: add a version (secretVersionAdder) and read the versions' metadata (viewer), so
# the workflow skips a secret that already has an enabled version. Never a value (no secretAccessor), nothing
# project-wide. The account is named by its fixed email: this root never makes it, so the grants wait for the control
# plane's switch, which goes on only after genesis has run (a grant to an account that doesn't exist is refused).
resource "google_secret_manager_secret_iam_member" "admin_secrets_writer" {
  # Keys "<SECRET>-add_version" and "<SECRET>-metadata": plain words, which the plan guard can print.
  for_each = {
    for pair in setproduct(sort(keys(local.admin_secrets)), keys(local.admin_secrets_writer_roles)) :
    "${pair[0]}-${pair[1]}" => { secret = pair[0], role = local.admin_secrets_writer_roles[pair[1]] }
    if var.admin_control_plane
  }
  secret_id = google_secret_manager_secret.admin[each.value.secret].id
  role      = each.value.role
  member    = "serviceAccount:${var.service}-admin-secrets@${var.project_id}.iam.gserviceaccount.com"
}

resource "google_cloud_run_v2_service" "admin" {
  count = local.admin_count

  name                = local.admin_service
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = false

  template {
    service_account                  = google_service_account.admin.email
    max_instance_request_concurrency = 40
    timeout                          = "60s" # a page's lake read gives up at 25 s
    scaling {
      min_instance_count = 0
      # One instance: sessions are cached and sign-in attempts limited in memory (the records are in the bucket).
      max_instance_count = 1
    }
    containers {
      # The first apply runs Google's sample image, with no command: it has no shell and no uvicorn. deploy-admin
      # (deploy.yml) then sets the app's image and the admin's entrypoint together (docs/admin/README.md).
      image = "us-docker.pkg.dev/cloudrun/container/hello"
      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi" # the Catalog's per-build DuckDB files are on the in-memory filesystem
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }
      env {
        name  = "ADMIN_ORIGIN"
        value = "https://${var.admin_domain}"
      }
      env {
        name  = "ADMIN_STATE_BUCKET"
        value = one(module.admin_control[*].state_bucket)
      }
      env {
        name  = "ADMIN_CACHE_DIR"
        value = "/tmp/admin-cache"
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      # The writes (admin_control.tf): the control plane through the Cloud SQL connector as an IAM database user,
      # the jobs it may start in this region, and the bucket drafts' snapshots go to. No password secret.
      env {
        name  = "ADMIN_DB_INSTANCE"
        value = one(module.admin_control[*].db_instance)
      }
      env {
        name  = "ADMIN_DB_USER"
        value = one(module.admin_control[*].db_user)
      }
      env {
        name  = "ADMIN_DB_NAME"
        value = one(module.admin_control[*].db_name)
      }
      env {
        name  = "ADMIN_RUN_REGION"
        value = var.region
      }
      env {
        name  = "ADMIN_SNAPSHOT_BUCKET"
        value = one(module.admin_control[*].snapshots_bucket)
      }
      dynamic "env" {
        for_each = google_secret_manager_secret.admin
        content {
          name = local.admin_secrets[env.key]
          value_source {
            secret_key_ref {
              secret  = env.value.secret_id
              version = "latest"
            }
          }
        }
      }
      # /health answers 503 while the settings are incomplete, so a misconfigured revision never takes traffic.
      startup_probe {
        period_seconds    = 5
        timeout_seconds   = 3
        failure_threshold = 12
        http_get {
          path = "/health"
        }
      }
    }
  }

  lifecycle {
    # image, command, args: set by each deploy (deploy-admin). The rest as for the app's service (cloud_run.tf).
    ignore_changes = [
      template[0].containers[0].image, template[0].containers[0].command, template[0].containers[0].args,
      client, client_version, scaling,
    ]
    # Its database, its sign-in state and the snapshot bucket are the control plane's: without it, the service
    # would start with none of them.
    precondition {
      condition     = var.admin_control_plane
      error_message = "admin_enabled needs admin_control_plane: the service's database and buckets are the control plane's (admin_control.tf)."
    }
  }
  # The Cloud SQL grants it needs to connect (client, instanceUser) come from the bootstrap root, applied by the
  # owner before this one (admin_control.tf), so they are not in this list. The bucket grants are the control
  # plane's (module.admin_control).
  depends_on = [google_secret_manager_secret_iam_member.admin, module.admin_control]
}

resource "google_cloud_run_v2_service_iam_member" "admin_public" {
  count = local.admin_count

  name     = google_cloud_run_v2_service.admin[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# deploy-admin (deploy.yml) puts the app's image on this service: Cloud Run Developer, on this service only. The other
# half, acting as the admin's account, is genesis's (genesis/iam.tf, deploy_acts_as_admin): no pipeline account may
# grant that, and the plan guard refuses it here.
resource "google_cloud_run_v2_service_iam_member" "admin_deploy" {
  count = local.admin_count

  name     = google_cloud_run_v2_service.admin[0].name
  location = var.region
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deploy.email}"
}

# Before this applies: registry-coffee-tf-apply, the account that applies, is a verified owner of the domain in Search
# Console (Google checks the caller, not the project) and the CAA record allows pki.goog (docs/admin/README.md). Afterwards: the CNAME admin -> ghs.googlehosted.com.
resource "google_cloud_run_domain_mapping" "admin" {
  count = local.admin_count

  name     = var.admin_domain
  location = var.region
  metadata {
    namespace = var.project_id
  }
  spec {
    route_name = google_cloud_run_v2_service.admin[0].name
  }
}

# Any ERROR line or 5xx: a lake read that failed, the sign-in state unreadable, or the service switched off.
resource "google_monitoring_alert_policy" "admin_errors" {
  count = local.admin_count

  display_name = "admin.registry.coffee: errors"
  combiner     = "OR"
  conditions {
    display_name = "ERROR log or 5xx"
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"cloud_run_revision\"",
        "resource.labels.service_name=\"${local.admin_service}\"",
        "(severity>=ERROR OR httpRequest.status>=500)",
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

# An email whenever the passkeys change: enrollment, a passkey added, a recovery code used. None should surprise.
resource "google_monitoring_alert_policy" "admin_passkeys" {
  count = local.admin_count

  display_name = "admin.registry.coffee: passkeys changed"
  combiner     = "OR"
  conditions {
    display_name = "enroll, add_passkey or recover succeeded"
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"cloud_run_revision\"",
        "resource.labels.service_name=\"${local.admin_service}\"",
        "jsonPayload.event=\"admin_auth\"",
        "jsonPayload.outcome=\"ok\"",
        "jsonPayload.action=(\"enroll\" OR \"add_passkey\" OR \"recover\")",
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

# The language decision's revisit trigger (docs/design/admin-registry.md §7.1): container startup p95 above 2 s over
# an hour, with at least admin_cold_start_min_samples starts, means revisit Go against Python.
# - The metric is run.googleapis.com/container/startup_latencies (BETA; a DELTA distribution in ms, sampled every
#   60 s), on cloud_run_revision among other resources, so the PromQL needs monitored_resource. It measures the
#   container's start, not the first request's own work.
# - PromQL names (Cloud Monitoring's mapping: the first / becomes :, other special characters _, and a distribution
#   is a histogram with _bucket, _count and _sum): run_googleapis_com:container_startup_latencies_bucket and _count.
# - condition_prometheus_query_language is in hashicorp/google 6.x (checked in the 6.50.0 schema). A threshold
#   condition couldn't also require a minimum number of starts.
resource "google_monitoring_alert_policy" "admin_cold_start" {
  count = local.admin_count

  display_name = "admin.registry.coffee: cold start p95 > 2 s"
  combiner     = "OR"
  conditions {
    display_name = "container startup p95 over 1 h, at least ${var.admin_cold_start_min_samples} starts"
    condition_prometheus_query_language {
      query    = <<-EOT
        histogram_quantile(0.95, sum by (le) (increase(run_googleapis_com:container_startup_latencies_bucket{monitored_resource="cloud_run_revision",service_name="${local.admin_service}"}[1h]))) > 2000
        and on() sum(increase(run_googleapis_com:container_startup_latencies_count{monitored_resource="cloud_run_revision",service_name="${local.admin_service}"}[1h])) >= ${var.admin_cold_start_min_samples}
      EOT
      duration = "0s"
    }
  }
  documentation {
    content   = "admin cold start p95 > 2 s: revisit the Go vs Python decision (docs/design/admin-registry.md §7.1)."
    mime_type = "text/markdown"
  }
  alert_strategy {
    auto_close = "86400s"
  }
  notification_channels = [google_monitoring_notification_channel.owner.id]
}

output "admin_url" {
  description = "The admin service's run.app URL (admin.registry.coffee once the domain mapping is live); null while admin_enabled is off."
  value       = one(google_cloud_run_v2_service.admin[*].uri)
}

output "admin_state_bucket" {
  description = "The admin's sign-in state bucket; null while admin_control_plane is off."
  value       = one(module.admin_control[*].state_bucket)
}
