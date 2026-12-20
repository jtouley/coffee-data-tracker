# What this root made before genesis, now the genesis root's (src/terraform/genesis/imports.tf adopts
# them unchanged). Forgotten here, never destroyed: Terraform 1.9.3+ plans a forget without reading the object, and the
# bootstrap guard allows exactly these forgets (BOOTSTRAP_FORGET_ALLOWED in scripts/tf_plan_guard.py). The first
# bootstrap-apply run after genesis forgets them; after that these blocks match nothing and change nothing.

removed {
  from = google_iam_workload_identity_pool.tf_plan
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_iam_workload_identity_pool_provider.tf_plan
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_service_account.tf_plan
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_service_account_iam_member.tf_plan_from_github
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_iam_workload_identity_pool.tf_apply
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_iam_workload_identity_pool_provider.tf_apply
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_service_account.tf_apply
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_service_account_iam_member.tf_apply_from_github
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket.tf_plans
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket_iam_member.tf_plan_state
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket_iam_member.tf_apply_state
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_plan_object
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket_iam_member.tf_plan_plans
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket_iam_member.tf_apply_plans
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_billing_account_iam_member.tf_apply
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_bucket_reader
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_bucket_admin
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_service_accounts
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_repository
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_secrets
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_log_exclusions
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_log_exclusions_reader
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_project_iam_custom_role.tf_budget_reader
  lifecycle {
    destroy = false
  }
}

removed {
  from = google_service_account_iam_member.tf_apply_acts_as
  lifecycle {
    destroy = false
  }
}
