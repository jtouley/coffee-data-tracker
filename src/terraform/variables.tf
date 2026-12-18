variable "project_id" {
  description = "The GCP project the app runs in: the original coffee-data-tracker project."
  type        = string
  default     = "coffee-data-tracker"
}

variable "region" {
  description = "Cloud Run region. us-central1 supports domain mappings."
  type        = string
  default     = "us-central1"
}

variable "github_repo" {
  description = "owner/name of the repository whose main branch may deploy (Workload Identity Federation)."
  type        = string
  default     = "jtouley/coffee-data-tracker"
}

# The numeric ids as well as the name, as in the bootstrap (src/terraform/bootstrap/variables.tf, the same values): a
# name can be deleted and registered again by someone else, an id can't.
variable "github_repository_id" {
  description = "GitHub's numeric id of var.github_repo (the token's repository_id claim)."
  type        = string
  default     = "778310280"
}

variable "github_repository_owner_id" {
  description = "GitHub's numeric id of the repository's owner (the token's repository_owner_id claim)."
  type        = string
  default     = "14210040"
}

variable "domain" {
  description = "The app's own hostname."
  type        = string
  default     = "app.registry.coffee"
}

variable "site_url" {
  description = "The public site the app links to; match the SITE_URL repository variable."
  type        = string
  default     = "https://registry.coffee"
}

variable "support_email" {
  description = "Where the app's beta-invite requests go; match the SUPPORT_EMAIL repository variable."
  type        = string
  default     = "support@registry.coffee"
}

variable "billing_account" {
  description = "Billing account id (XXXXXX-XXXXXX-XXXXXX) for the monthly budget alert."
  type        = string
  sensitive   = true
}

variable "owner_email" {
  description = "Where budget, error and uptime alerts go."
  type        = string
  sensitive   = true
}

variable "budget_usd" {
  description = "Monthly budget; alerts at 50%, 90% and 100%. The runbook estimates $9-14 a month (app + ingestion jobs + two Cloud NAT gateways and their static IPs, docs/ingestion/RUNBOOK.md, Cost), so the first email ($10) can fire in a normal month; raise this if it is noise."
  type        = number
  default     = 20
}

variable "service" {
  description = "Name of the Cloud Run service and its Artifact Registry repository."
  type        = string
  default     = "registry-coffee"
}

variable "admin_domain" {
  description = "The admin's own hostname (admin.tf): its sign-in origin and passkeys' relying party."
  type        = string
  default     = "admin.registry.coffee"
}

variable "admin_enabled" {
  description = "Creates the admin's service, its public invoker, its domain mapping and its alerts (admin.tf). Turn on in ci.tfvars once ADMIN_SESSION_SECRET, ADMIN_ENROLL_TOKEN and ADMIN_HF_TOKEN each have an enabled version (docs/admin/README.md, \"Deploying\"): the service reads them at version latest, and Cloud Run refuses to create it before that."
  type        = bool
  default     = false
}

variable "admin_control_plane" {
  description = "Manages the admin's control plane (modules/admin_control: its Cloud SQL instance, database and user, its two buckets and their object grants). Off: GitHub's plan and apply accounts can't read those (admin_control.tf says why), and admin_enabled needs it on."
  type        = bool
  default     = false
}

variable "admin_cold_start_min_samples" {
  description = "Container starts an hour needs before the admin's cold-start alert can fire, so one slow start never pages (docs/design/admin-registry.md §7.1)."
  type        = number
  default     = 3
}

variable "email" {
  description = "Email recovery (docs/app/signup-ux-spec.md §5): mounts the EMAIL_KEY and RESEND_API_KEY secrets on the app and adds the \"email not sent\" alert. The secrets themselves always exist; turning this off only unmounts them. Turn on after the Resend domain is verified and both secrets have values (RUNNING.md, \"Email\")."
  type        = bool
  default     = false
}

variable "usage_dataset" {
  description = "owner/name of the private Hugging Face dataset the usage collector appends to; never published."
  type        = string
  default     = "jtouley/coffee-usage"
}

variable "usage_enabled" {
  description = "Creates the usage collector's service, its public invoker, its request-log exclusion and its alert (usage.tf). Turn on in ci.tfvars once the apply account can act as registry-coffee-usage and write log exclusions (RUNNING.md, \"Usage\"); before that an apply would fail partway."
  type        = bool
  default     = false
}

variable "usage_token" {
  description = "Mounts the USAGE_HF_TOKEN secret on the usage collector as HF_TOKEN. The secret always exists; turn this on once it has a value (RUNNING.md, \"Usage\")."
  type        = bool
  default     = false
}

variable "usage_image" {
  description = "The image the usage collector runs: an app image deploy.yml built from main, by digest (`<region>-docker.pkg.dev/<project>/<service>/app@sha256:<64 hex>`), set in ci.tfvars. Empty is the default, and refused while usage_enabled is on (usage.tf's precondition). Never a tag: a tag moves, a digest doesn't."
  type        = string
  default     = ""
  validation {
    condition     = var.usage_image == "" || can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/[a-z0-9-]+/[a-z0-9-]+/app@sha256:[0-9a-f]{64}$", var.usage_image))
    error_message = "usage_image must be the app's image pinned by digest: <region>-docker.pkg.dev/<project>/<repository>/app@sha256:<64 hex>, from deploy.yml's run on main (its attest job signs it). A tag such as :latest is refused."
  }
}

variable "open_signup" {
  type        = bool
  default     = false
  description = "Allow self-service member registration after owner setup."
}

variable "play_signing_sha256" {
  type        = string
  default     = ""
  description = "Colon-separated SHA-256 fingerprint of the Play app signing certificate."

  validation {
    condition     = var.play_signing_sha256 == "" || can(regex("^(?:[A-Fa-f0-9]{2}:){31}[A-Fa-f0-9]{2}$", trimspace(var.play_signing_sha256)))
    error_message = "play_signing_sha256 must be empty or 32 colon-separated hex octets (SHA-256 fingerprint)."
  }
}
