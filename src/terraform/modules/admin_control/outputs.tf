output "db_instance" {
  description = "The instance's connection name (ADMIN_DB_INSTANCE)."
  value       = google_sql_database_instance.admin.connection_name
}

output "db_user" {
  description = "The admin's IAM database user (ADMIN_DB_USER)."
  value       = google_sql_user.admin.name
}

output "db_name" {
  description = "The admin's database (ADMIN_DB_NAME)."
  value       = google_sql_database.admin.name
}

output "state_bucket" {
  description = "The sign-in state's bucket (ADMIN_STATE_BUCKET)."
  value       = google_storage_bucket.admin_state.name
}

output "snapshots_bucket" {
  description = "The drafts' snapshots bucket (ADMIN_SNAPSHOT_BUCKET; the build job's read-only mount)."
  value       = google_storage_bucket.admin_snapshots.name
}
