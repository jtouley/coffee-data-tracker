mock_provider "google" {}

run "growth_isolated" {
  command = plan
  variables {
    verdict_model   = "test"
    ingest_image    = "test.example/test/ingest@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    billing_account = "000000-000000-000000"
    owner_email     = "test@example.org"
  }
  plan_options {
    target = [google_project_service.growth_firestore, google_service_account.growth, google_secret_manager_secret_iam_member.growth]
  }
  assert {
    condition = length(google_service_account.growth) == 4 && length(google_secret_manager_secret.growth) == 4 && length(google_secret_manager_secret_iam_member.growth) == 8 && alltrue(flatten([
      for secret, identity in { "instagram-publish" = "instagram", "youtube-publish" = "youtube", "instagram-read" = "analytics", "youtube-read" = "analytics" } : [
        for role in ["secretAccessor", "secretVersionAdder"] :
        google_secret_manager_secret_iam_member.growth["${secret}-${role}"].secret_id == "growth-${secret}" &&
        google_secret_manager_secret_iam_member.growth["${secret}-${role}"].member == "serviceAccount:growth-${identity}@${var.project_id}.iam.gserviceaccount.com" &&
        google_secret_manager_secret_iam_member.growth["${secret}-${role}"].role == "roles/secretmanager.${role}"
      ]
    ]))
    error_message = "Only each publisher and analytics may access and rotate their own grants."
  }
}
