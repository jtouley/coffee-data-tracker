# Checked-in settings for every plan of this root, and their one source: GitHub's plan and apply
# (terraform-plan.yml, terraform-apply.yml) and the historical hand commands in RUNNING.md and RUNBOOK.md all pass it
# with `-var-file=ci.tfvars`, after terraform.tfvars, so a value set here wins over the same one there. A local plan
# for reading must pass it too, or it proposes undoing these (the usage collector would be destroyed, and the admin's
# service once admin_enabled is on). Not an *.auto.tfvars: every route loads it explicitly
# (tests/test_usage_collector.py checks the runbooks' commands). Only real, public values go here,
# never a placeholder.
#
# Where the other values come from in CI (docs/ingestion/RUNBOOK.md section 9):
# - repository secrets TF_VAR_BILLING_ACCOUNT and TF_VAR_OWNER_EMAIL: billing_account and owner_email;
# - repository variable TF_VAR_INGEST_SCHEDULE_ENABLED (required), and TF_VAR_EMAIL, TF_VAR_BUDGET_USD and
#   TF_VAR_INGEST_JOB_MEMORY (optional: unset means the default): the values the owner's terraform.tfvars holds today.
# ingest_image is pinned here, below, and nowhere else: no workflow reads a TF_VAR_INGEST_IMAGE variable any more.
# Once those values have moved here and a shell plan with only the two private values in terraform.tfvars says
# "No changes", this file can become ci.auto.tfvars, with the docs that say "terraform.tfvars" updated with it.

# Claude's coffee-or-not verdicts for the build job; the same value as the VERDICT_MODEL repository variable.
verdict_model = "claude-haiku-5-5"

# The usage collector (usage.tf). usage_image: an app image deploy.yml built from main, by digest (the "Build and push"
# step's log and the attest job name it). Bumping it here, in a PR, is how the collector is deployed; deploy.yml tags
# the digest set here so the registry's cleanup keeps it. usage_enabled: true once the apply account can act as the
# collector's account, write log exclusions, create the loss alert's Logging notification rule
# (logging.notificationRules.create/get/list/update in tfApplyLogExclusions) and read the registry; usage_token: true
# once the USAGE_HF_TOKEN secret has an enabled version (RUNNING.md, "Usage"). usage_enabled needs both usage_image and
# usage_token (usage.tf's precondition).
# Pinned: deploy.yml run 44253151612 on main at 10de76a (#181), "Build and push" step; its attest job signed this
# digest (attestation 68996644).
usage_image   = "us-central1-docker.pkg.dev/coffee-data-tracker/registry-coffee/app@sha256:5945b9b7628093efb159d425584b05c0b8e4a6776a1b83ee4fe2f8d967d1c537"
usage_enabled = true
usage_token   = true

# The admin's control plane (admin_control.tf): its Cloud SQL instance, database and IAM user, its two buckets and
# their object grants. admin_control.tf's import blocks adopt the instance, the buckets and the grants; the database
# and the user didn't exist, so Terraform makes them. On since genesis and the bootstrap's apply gave the plan and apply
# accounts those reads and writes (docs/admin/README.md, "Deploying"): without them every plan of this root fails with
# a 403. Turning it off again would plan the destroy of all of it, which the plan guard refuses.
admin_control_plane = true

# The admin (admin.tf). admin_enabled: true once the three secrets the first apply made empty (ADMIN_SESSION_SECRET,
# ADMIN_ENROLL_TOKEN, ADMIN_HF_TOKEN) each have an enabled version; that apply then creates the service, its public
# invoker, its domain mapping and its alerts. Before that, Cloud Run would refuse the service (it reads each secret
# at version latest) and the apply would fail partway. The order: docs/admin/README.md, "Deploying".
admin_enabled = true

# The image every ingest job runs, by digest (ingestion.tf's ingest_image; the ingest-image-pinned guard checks it).
# Bumping it here, in a PR, is how the jobs move to a new build: deploy.yml builds and signs an ingest image for each
# commit but deploys none. Read the digest for a commit with docs/ingestion/verified-ingest-image.sh (RUNBOOK.md
# section 1). Where terraform.tfvars also sets ingest_image, this value wins; a `-var ingest_image=...` by hand wins
# over both, for that one plan only.
# An image built before 302b4191 (#353) has no AlreadyStarted check: pin one only with max_retries back at 0 on the four
# crawl jobs that leave from a static IP (ingestion.tf's Retries comment), or a retry re-asks stores that refused.
# Pinned: deploy.yml run 53077303735 on main at 2f8b8b81 (#416), ingest-image job's push; its attest step signed this
# digest (attestation 89640179: deploy.yml, refs/heads/main, commit 2f8b8b81). To go back: the image before it, the last
# from before covenant, built from 8aedd003 (#374), is
# ingest@sha256:9a0f0b9ba9172981a8ae437cd659221b19e8db0fed765e832f38f90f44d4d98d (RUNBOOK.md section 1: while it is
# pinned, name the release on every rollback).
ingest_image = "us-central1-docker.pkg.dev/coffee-data-tracker/registry-coffee/ingest@sha256:acad5c937dcae711310d73eb6dbb86f9e5aa2cbf794fb5fa3056caa99462589f"
