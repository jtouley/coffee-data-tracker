# The Google Play upload key, made and kept in Secret Manager: never on a laptop, in chat or in Terraform's state.
# Terraform makes the empty secret and two accounts; the value is only ever a version that
# .github/workflows/play-upload-key.yml adds, once, and that android.yml's sign job reads (android/README.md).
#
# One secret, one JSON payload {"keystore_b64", "alias", "password"}: the keystore and the passwords that open it are
# one value, written in one version and read in one call, so `latest` can never pair a keystore with another
# version's password, and each account needs one grant on one secret. The PKCS12 keystore uses one password for the
# store and the key. A payload is about 4 KiB, well under Secret Manager's 64 KiB.
#
# Both accounts are granted on this secret only (secret-level IAM, nothing project-wide):
#   play-keygen  adds versions and reads metadata (secretVersionAdder + viewer): the workflow refuses when the secret
#                already holds an enabled version. It can't read a value back (no secretAccessor).
#   play-sign    reads the value (secretAccessor). It can't add, disable or destroy a version.
# Who may sign in as them is the genesis root's (src/terraform/genesis/play.tf): their own pools, pinned to one
# workflow file each on main, run by hand. The main pipeline can't change that: its guard refuses any workload
# identity change, and its apply account holds no IAM on service accounts.

resource "google_secret_manager_secret" "play_upload" {
  secret_id = "play-upload-keystore"
  replication {
    auto {}
  }
  lifecycle { prevent_destroy = true } # deleting it deletes the only copy of the upload key
  depends_on = [google_project_service.apis]
}

resource "google_service_account" "play_keygen" {
  account_id   = "${var.service}-play-keygen"
  display_name = "Play upload key: generate once (GitHub Actions)"
}

resource "google_service_account" "play_sign" {
  account_id   = "${var.service}-play-sign"
  display_name = "Play upload key: sign bundles (GitHub Actions)"
}

resource "google_secret_manager_secret_iam_member" "play_keygen" {
  for_each = {
    add_version = "roles/secretmanager.secretVersionAdder"
    metadata    = "roles/secretmanager.viewer"
  }
  secret_id = google_secret_manager_secret.play_upload.id
  role      = each.value
  member    = "serviceAccount:${google_service_account.play_keygen.email}"
}

resource "google_secret_manager_secret_iam_member" "play_sign" {
  secret_id = google_secret_manager_secret.play_upload.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.play_sign.email}"
}
