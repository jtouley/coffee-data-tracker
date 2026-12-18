# Growth owns its workloads separately. This root owns only the API switch,
# runtime identities and empty secret containers with per-grant permissions.
# Credential versions are written by OAuth consent and rotation outside Terraform.
locals {
  growth_grants = {
    "instagram-publish" = "instagram"
    "youtube-publish"   = "youtube"
    "instagram-read"    = "analytics"
    "youtube-read"      = "analytics"
  }
}

resource "google_project_service" "growth_firestore" {
  service            = "firestore.googleapis.com"
  disable_on_destroy = false
}

resource "google_service_account" "growth" {
  for_each   = toset(["generation", "instagram", "youtube", "analytics"])
  account_id = "growth-${each.key}"
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret" "growth" {
  for_each  = local.growth_grants
  secret_id = "growth-${each.key}"
  replication {
    auto {}
  }
  lifecycle { prevent_destroy = true }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "growth" {
  for_each = merge([for grant, workload in local.growth_grants : {
    for role in ["secretAccessor", "secretVersionAdder"] : "${grant}-${role}" => {
      grant = grant, workload = workload, role = role
    }
  }]...)
  secret_id = google_secret_manager_secret.growth[each.value.grant].secret_id
  role      = "roles/secretmanager.${each.value.role}"
  member    = "serviceAccount:${google_service_account.growth[each.value.workload].account_id}@${var.project_id}.iam.gserviceaccount.com"
}
