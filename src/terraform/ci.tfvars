# Checked-in settings for every plan of this root, and their one source: GitHub's plan and apply
# (terraform-plan.yml, terraform-apply.yml) and the owner's scripts (scripts/tf_break_glass.sh,
# docs/ingestion/final-shell-run.sh) and the hand commands in RUNNING.md and RUNBOOK.md all pass it with
# `-var-file=ci.tfvars`, after terraform.tfvars, so a value set here wins over the same one there. Any other plan by
# hand must pass it too, or it proposes undoing these (the usage collector would be destroyed, and the admin's
# service once admin_enabled is on). Not an *.auto.tfvars: every route loads it explicitly
# (tests/test_usage_collector.py checks the scripts and the runbooks' commands). Only real, public values go here,
# never a placeholder.
#
# Where the other values come from in CI (docs/ingestion/RUNBOOK.md section 9):
# - repository secrets TF_VAR_BILLING_ACCOUNT and TF_VAR_OWNER_EMAIL: billing_account and owner_email;
# - repository variables TF_VAR_INGEST_IMAGE (required; ingest_image below wins over it) and
#   TF_VAR_INGEST_SCHEDULE_ENABLED (required), and
#   TF_VAR_EMAIL, TF_VAR_BUDGET_USD and TF_VAR_INGEST_JOB_MEMORY (optional: unset means the default): the values the
#   owner's terraform.tfvars holds today.
# Once those values have moved here and a shell plan with only the two private values in terraform.tfvars says
# "No changes", this file can become ci.auto.tfvars, with the docs that say "terraform.tfvars" updated with it.

# The ingest jobs' image (ingestion.tf), by digest: every job runs it. Set here, it wins over the TF_VAR_INGEST_IMAGE
# repository variable (still required by the workflow, and used to scrub logs) and over terraform.tfvars; a hand
# plan's `-var ingest_image=...` after `-var-file=ci.tfvars` still wins over it (RUNBOOK §4). Bumping it here, in a PR,
# deploys a new image through terraform-apply.yml. The image must also be tagged `pinned-<commit>` (RUNBOOK §4) before
# the registry's cleanup reaches it (30 days, artifact_registry.tf).
# Pinned: deploy.yml run 48482479033 on main at 92a0b76 (with #275's Shopify pace), "ingest-image" job; that job
# signed this digest (attestation 79074042).
ingest_image = "us-central1-docker.pkg.dev/coffee-data-tracker/registry-coffee/ingest@sha256:a1e27dc68591f336df29dfb1d358c30775f5581818b082971c912751b9ff8032"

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

# The admin (admin.tf). admin_enabled: true once the three secrets the first apply made empty (ADMIN_SESSION_SECRET,
# ADMIN_ENROLL_TOKEN, ADMIN_HF_TOKEN) each have an enabled version; that apply then creates the service, its public
# invoker, its domain mapping and its alerts. Before that, Cloud Run would refuse the service (it reads each secret
# at version latest) and the apply would fail partway. The order: docs/admin/README.md, "Deploying".
admin_enabled = false
