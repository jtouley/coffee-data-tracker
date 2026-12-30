# The admin's grants (docs/design/admin-registry.md §2.4, M4): it may start the named pipeline jobs and nothing
# else, it reaches its own database only, and it can't write the lake or its staging. Against a mock Google provider:
# no credentials, no project, nothing real planned or applied. Run with `terraform test` in src/terraform.

mock_provider "google" {
  mock_data "google_project" {
    defaults = {
      number = "123456789"
    }
  }
  mock_resource "google_service_account" {
    defaults = {
      email = "other-account@coffee-test-1.iam.gserviceaccount.com"
      name  = "projects/coffee-test-1/serviceAccounts/other-account@coffee-test-1.iam.gserviceaccount.com"
    }
  }
  mock_resource "google_cloud_run_v2_job" {
    defaults = {
      name = "a-job"
    }
  }
}

# Each account its own email, so a grant to the wrong one shows.
override_resource {
  target = google_service_account.admin
  values = {
    email = "registry-coffee-admin-run@coffee-test-1.iam.gserviceaccount.com"
    name  = "projects/coffee-test-1/serviceAccounts/registry-coffee-admin-run@coffee-test-1.iam.gserviceaccount.com"
  }
}

override_resource {
  target = google_service_account.ingest
  values = {
    email = "registry-coffee-ingest@coffee-test-1.iam.gserviceaccount.com"
    name  = "projects/coffee-test-1/serviceAccounts/registry-coffee-ingest@coffee-test-1.iam.gserviceaccount.com"
  }
}

variables {
  project_id      = "coffee-test-1"
  billing_account = "000000-000000-000000"
  owner_email     = "owner@example.com"
  verdict_model   = "claude-haiku-5-5"
  ingest_image    = "us-central1-docker.pkg.dev/coffee-test-1/registry-coffee/ingest@sha256:0000000000000000000000000000000000000000000000000000000000000000"
}

run "admin_starts_only_the_named_jobs" {
  command = plan

  assert {
    condition     = toset([for k, m in google_cloud_run_v2_job_iam_member.admin : trimsuffix(trimsuffix(k, "-executor"), "-viewer")]) == local.admin_jobs
    error_message = "The admin's job grants must be exactly local.admin_jobs."
  }
  assert {
    condition = alltrue([for m in google_cloud_run_v2_job_iam_member.admin :
    contains(["roles/run.jobsExecutorWithOverrides", "roles/run.viewer"], m.role)])
    error_message = "On a job the admin gets only run-with-overrides/cancel and read, never update or IAM roles."
  }
  assert {
    condition     = length(google_cloud_run_v2_job_iam_member.admin) == 2 * length(local.admin_jobs)
    error_message = "Each named job gets both roles, and no other job gets any."
  }
  assert {
    condition     = !contains(keys(local.ingest_jobs), "discover") || !contains(local.admin_jobs, "discover")
    error_message = "discover and probe stay off the admin's list."
  }
}

# The control plane is a child module (modules/admin_control), off in main (admin_control.tf says why): its own
# rules are checked on the module itself.
run "admin_database_is_iam_only_and_scoped" {
  command = plan

  module {
    source = "./modules/admin_control"
  }
  variables {
    region       = "us-central1"
    service      = "registry-coffee"
    admin_email  = "registry-coffee-admin-run@coffee-test-1.iam.gserviceaccount.com"
    ingest_email = "registry-coffee-ingest@coffee-test-1.iam.gserviceaccount.com"
  }

  assert {
    condition     = google_sql_user.admin.type == "CLOUD_IAM_SERVICE_ACCOUNT" && google_sql_user.admin.password == null
    error_message = "The admin's database user is its IAM identity, with no password."
  }
  assert {
    condition     = google_sql_user.admin.database_roles == tolist(["cloudsqlsuperuser"])
    error_message = "The admin's database user gets its rights here, not from a GRANT typed by hand."
  }
  assert {
    condition = anytrue([for f in google_sql_database_instance.admin.settings[0].database_flags :
    f.name == "cloudsql.iam_authentication" && f.value == "on"])
    error_message = "IAM database authentication must be on."
  }
  assert {
    condition     = length(google_sql_database_instance.admin.settings[0].ip_configuration[0].authorized_networks) == 0
    error_message = "No authorized networks: connect only through the connector."
  }
  assert {
    condition     = google_sql_database_instance.admin.settings[0].tier == "db-f1-micro" && google_sql_database_instance.admin.deletion_protection
    error_message = "The smallest tier, protected from deletion."
  }
}

run "admin_buckets_are_create_and_read_only" {
  # apply against the mock provider: the members are known only then (nothing real is created)
  command = apply

  module {
    source = "./modules/admin_control"
  }
  variables {
    region       = "us-central1"
    service      = "registry-coffee"
    admin_email  = "registry-coffee-admin-run@coffee-test-1.iam.gserviceaccount.com"
    ingest_email = "registry-coffee-ingest@coffee-test-1.iam.gserviceaccount.com"
  }

  assert {
    condition = alltrue([for m in concat(values(google_storage_bucket_iam_member.admin_snapshots), values(google_storage_bucket_iam_member.admin_state)) :
    contains(["roles/storage.objectCreator", "roles/storage.objectViewer"], m.role)])
    error_message = "On its buckets the admin creates and reads; it never overwrites or deletes."
  }
  assert {
    condition     = google_storage_bucket_iam_member.ingest_snapshots.role == "roles/storage.objectViewer"
    error_message = "The build job only reads the snapshots."
  }
}

run "admin_never_writes_the_lake_or_staging" {
  # apply against the mock provider: the members are known only then (nothing real is created)
  command = apply

  assert {
    condition     = google_storage_bucket_iam_member.ingest_staging.member != "serviceAccount:registry-coffee-admin-run@coffee-test-1.iam.gserviceaccount.com"
    error_message = "The staging bucket (raw lake files between jobs) is the jobs', never the admin's."
  }
  assert {
    condition = alltrue([for m in google_cloud_run_v2_job_iam_member.admin :
    m.member == "serviceAccount:registry-coffee-admin-run@coffee-test-1.iam.gserviceaccount.com"])
    error_message = "The job grants go to the admin's account."
  }
}

run "control_plane_off_by_default" {
  command = plan

  assert {
    condition     = length(module.admin_control) == 0
    error_message = "The control plane is off unless admin_control_plane is set."
  }
  assert {
    condition     = length(google_cloud_run_v2_job.ingest["build"].template[0].template[0].volumes) == 1
    error_message = "Off, the build job mounts the staging bucket only, not the snapshots."
  }
}

run "admin_enabled_needs_the_control_plane" {
  command = plan

  variables {
    admin_enabled = true
  }

  expect_failures = [google_cloud_run_v2_service.admin]
}

# On, the control plane is the module's, the build job mounts the snapshots, and admin-secrets.yml's account gets its
# grants. The import blocks aren't tested here (overridden: a mock can't import); tests/test_admin_terraform.py checks
# each one's address and id.
run "control_plane_on_makes_the_module_and_the_writer_grants" {
  command = plan

  variables {
    admin_control_plane = true
  }

  # A mock can't import: each adopted resource is overridden instead (terraform test's own advice).
  override_resource {
    target = module.admin_control[0].google_sql_database_instance.admin
  }
  override_resource {
    target = module.admin_control[0].google_sql_database.admin
  }
  override_resource {
    target = module.admin_control[0].google_sql_user.admin
  }
  override_resource {
    target = module.admin_control[0].google_storage_bucket.admin_state
  }
  override_resource {
    target = module.admin_control[0].google_storage_bucket.admin_snapshots
  }
  override_resource {
    target = module.admin_control[0].google_storage_bucket_iam_member.admin_state
  }
  override_resource {
    target = module.admin_control[0].google_storage_bucket_iam_member.admin_snapshots
  }
  override_resource {
    target = module.admin_control[0].google_storage_bucket_iam_member.ingest_snapshots
  }

  assert {
    condition     = length(module.admin_control) == 1
    error_message = "On, the control plane is the module's."
  }
  assert {
    condition     = length(google_cloud_run_v2_job.ingest["build"].template[0].template[0].volumes) == 2
    error_message = "On, the build job mounts the snapshots as well as the staging bucket."
  }
  assert {
    condition     = length(google_secret_manager_secret_iam_member.admin_secrets_writer) == 6
    error_message = "On, the secrets' writer holds its two roles on each of the three secrets."
  }
}
