variable "project_id" {
  description = "The main root's var.project_id: the buckets' name prefix."
  type        = string
}

variable "region" {
  description = "The main root's var.region."
  type        = string
}

variable "service" {
  description = "The main root's var.service: the instance's name prefix."
  type        = string
}

variable "admin_email" {
  description = "The admin's service account (admin.tf): its IAM database user and its object grants."
  type        = string
}

variable "ingest_email" {
  description = "The ingest account (ingestion.tf): reads the snapshots."
  type        = string
}
