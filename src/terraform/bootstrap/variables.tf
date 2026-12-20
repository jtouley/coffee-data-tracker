variable "project_id" {
  description = "The project src/terraform/ manages (its var.project_id)."
  type        = string
  default     = "coffee-data-tracker"
}

variable "region" {
  description = "The main root's region (its var.region)."
  type        = string
  default     = "us-central1"
}

variable "service" {
  description = "The main root's var.service: the prefix of the accounts, the image repository and the jobs it manages."
  type        = string
  default     = "registry-coffee"
}
