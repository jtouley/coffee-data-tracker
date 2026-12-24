# The admin's control plane (docs/admin/README.md, docs/design/admin-registry.md §2-3, §5.3): its Cloud SQL
# database, the bucket of its sign-in state, the bucket drafts' decisions snapshots go to, and the object grants on
# both. Called from admin_control.tf only while var.admin_control_plane is on (off: see there).
#
# The admin's service account (admin.tf) gets, beyond what admin.tf gives it:
#   - Cloud SQL: an IAM database user on this one instance (no password anywhere);
#   - both buckets: create and read objects, never overwrite or delete them (creating an object that exists needs
#     delete permission, which no one here has, so every record is written once).
# The ingest account reads the snapshots (the build job mounts the bucket read-only for a draft build).

terraform {
  required_providers {
    google = {
      source = "hashicorp/google"
    }
  }
}

# The smallest Cloud SQL for PostgreSQL (shared core, zonal, 10 GB SSD), with IAM database authentication and a
# public IP that no network is authorized on, so the only way in is the Cloud SQL connector with an IAM identity and
# a client certificate. Daily backups, kept 7; point-in-time recovery off (the audit trail is append-only and small;
# turn it on if a day's loss matters).
resource "google_sql_database_instance" "admin" {
  name                = "${var.service}-admin"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = true

  settings {
    edition                     = "ENTERPRISE" # shared-core tiers exist only in Enterprise; PostgreSQL 16 defaults to Plus
    deletion_protection_enabled = true         # also refuses a delete from the console or gcloud, not only Terraform
    tier                        = "db-f1-micro"
    availability_type           = "ZONAL"
    disk_type                   = "PD_SSD"
    disk_size                   = 10
    disk_autoresize             = false

    database_flags {
      name  = "cloudsql.iam_authentication"
      value = "on"
    }

    ip_configuration {
      ipv4_enabled = true
      ssl_mode     = "TRUSTED_CLIENT_CERTIFICATE_REQUIRED" # the connector's short-lived certificates only
    }

    backup_configuration {
      enabled                        = true
      start_time                     = "02:00" # UTC
      point_in_time_recovery_enabled = false
      backup_retention_settings {
        retained_backups = 7
      }
    }

    maintenance_window {
      day  = 4 # Thursday, away from Monday's crawls and Tuesday's release
      hour = 8
    }
  }
}

resource "google_sql_database" "admin" {
  name     = "admin"
  instance = google_sql_database_instance.admin.name
}

resource "google_sql_user" "admin" {
  name     = local.admin_db_user
  instance = google_sql_database_instance.admin.name
  type     = "CLOUD_IAM_SERVICE_ACCOUNT"
  # The right to create its schema (admin/controlplane.py) in the database above. This role should own that database, as
  # one made through the API; Google's docs don't say so, and the admin's first start is the test (#339). It is the only
  # predefined role Cloud SQL lets an IAM user have, and wider than that one right: its members can also install
  # extensions that need a superuser, create casts and make replication users, on this instance (the admin's alone).
  # The provider never reads roles back: a plan can't show one revoked by hand, or one a failed apply didn't assign.
  database_roles = ["cloudsqlsuperuser"]
}

# Connect (cloudsql.client) and log in as its IAM user (cloudsql.instanceUser), on this instance only: two project
# grants to the admin's account, conditioned on this instance. Project IAM is never written by the GitHub pipeline,
# so they are not here (src/terraform/bootstrap, the owner's).

# The sign-in state (passkeys, sessions, recovery codes, the spent enrollment record). Versioned, private, one region.
resource "google_storage_bucket" "admin_state" {
  name                        = "${var.project_id}-admin-state"
  location                    = upper(var.region)
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  versioning {
    enabled = true
  }
}

resource "google_storage_bucket_iam_member" "admin_state" {
  # Plain keys: the plan guard (scripts/tf_plan_guard.py) prints only addresses whose keys are plain words.
  for_each = { creator = "roles/storage.objectCreator", viewer = "roles/storage.objectViewer" }
  bucket   = google_storage_bucket.admin_state.name
  role     = each.value
  member   = "serviceAccount:${var.admin_email}"
}

# Drafts' decisions snapshots: the admin creates them, the build job reads them (mounted read-only), nobody rewrites
# them.
resource "google_storage_bucket" "admin_snapshots" {
  name                        = "${var.project_id}-admin-snapshots"
  location                    = upper(var.region)
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  versioning {
    enabled = true
  }
}

resource "google_storage_bucket_iam_member" "admin_snapshots" {
  for_each = { creator = "roles/storage.objectCreator", viewer = "roles/storage.objectViewer" }
  bucket   = google_storage_bucket.admin_snapshots.name
  role     = each.value
  member   = "serviceAccount:${var.admin_email}"
}

resource "google_storage_bucket_iam_member" "ingest_snapshots" {
  bucket = google_storage_bucket.admin_snapshots.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${var.ingest_email}"
}

locals {
  # The Cloud SQL user of a service account is its email without ".gserviceaccount.com".
  admin_db_user = trimsuffix(var.admin_email, ".gserviceaccount.com")
}
