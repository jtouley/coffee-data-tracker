# Email the owner about money, errors and downtime.

resource "google_monitoring_notification_channel" "owner" {
  display_name = "registry.coffee owner"
  type         = "email"
  labels = {
    email_address = var.owner_email
  }
  depends_on = [google_project_service.apis]
}

data "google_project" "this" {}

resource "google_billing_budget" "monthly" {
  billing_account = var.billing_account
  display_name    = "registry.coffee monthly"
  budget_filter {
    projects = ["projects/${data.google_project.this.number}"]
  }
  amount {
    specified_amount {
      currency_code = "USD"
      units         = tostring(var.budget_usd)
    }
  }
  dynamic "threshold_rules" {
    for_each = [0.5, 0.9, 1.0]
    content {
      threshold_percent = threshold_rules.value
    }
  }
  all_updates_rule {
    monitoring_notification_channels = [google_monitoring_notification_channel.owner.id]
  }
}

# Any ERROR line or 5xx response from the service. The app logs JSON with `severity` and `httpRequest.status`.
resource "google_monitoring_alert_policy" "errors" {
  display_name = "registry.coffee: errors"
  combiner     = "OR"
  conditions {
    display_name = "ERROR log or 5xx"
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"cloud_run_revision\"",
        "resource.labels.service_name=\"${google_cloud_run_v2_service.app.name}\"",
        "(severity>=ERROR OR httpRequest.status>=500)",
      ])
    }
  }
  alert_strategy {
    notification_rate_limit {
      period = "300s" # at most one email per 5 minutes
    }
    auto_close = "1800s"
  }
  notification_channels = [google_monitoring_notification_channel.owner.id]
}

resource "google_monitoring_uptime_check_config" "healthz" {
  display_name = "registry.coffee /health"
  timeout      = "10s"
  period       = "900s" # every 15 minutes: each check wakes the service from zero, so not more often
  http_check {
    path         = "/health" # not /healthz: Google's front end answers paths ending in "z" itself
    port         = 443
    use_ssl      = true
    validate_ssl = true
  }
  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project_id
      host       = trimsuffix(trimprefix(google_cloud_run_v2_service.app.uri, "https://"), "/")
    }
  }
}

resource "google_monitoring_alert_policy" "down" {
  display_name = "registry.coffee: down"
  combiner     = "OR"
  conditions {
    display_name = "/health failing"
    condition_threshold {
      filter          = "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\" AND resource.type=\"uptime_url\" AND metric.label.check_id=\"${google_monitoring_uptime_check_config.healthz.uptime_check_id}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = "1800s"
      aggregations {
        alignment_period     = "1800s"
        per_series_aligner   = "ALIGN_NEXT_OLDER"
        cross_series_reducer = "REDUCE_COUNT_FALSE"
        group_by_fields      = ["resource.label.*"]
      }
    }
  }
  notification_channels = [google_monitoring_notification_channel.owner.id]
}

# --- The weekly ingestion pipeline (ingestion.tf) ------------------------------------------------------------------
# Following Google's cloud-run-alert-configuration skill (references/jobs.md): alert at once on any failed execution of
# a job. `run.googleapis.com/job/completed_execution_count` (DELTA, resource cloud_run_job with job_name and location,
# metric label `result`) counts completed executions; in PromQL it is
# run_googleapis_com:job_completed_execution_count. It counts executions, not task attempts: an execution's result is
# decided after its retries (max_retries, job by job: ingestion.tf), so an attempt that dies and a retry that succeeds is
# one `succeeded` execution and sends no email (the dead attempt stays visible in job_manifests: a `running` row with
# no end row, and the retry's start row lists it under detail.dead_attempts). It fires on a failed retry, on the
# 240-minute timeout, or on a failed attempt of a job without retries; a crawl that hits its deadline exits 0 and
# isn't a failure.

# One policy per job, so the email names the job and its first command.
resource "google_monitoring_alert_policy" "ingest_job_failed" {
  for_each     = local.ingest_jobs
  display_name = "registry.coffee: ingest job ${each.key} failed"
  combiner     = "OR"
  conditions {
    display_name = "${each.key}: an execution ended failed"
    condition_prometheus_query_language {
      query    = <<-EOT
        sum(
          increase(run_googleapis_com:job_completed_execution_count{result="failed", job_name="${google_cloud_run_v2_job.ingest[each.key].name}", location="${var.region}"}[15m])
        ) by (job_name, location) > 0
      EOT
      duration = "0s" # page on the first failed execution
    }
  }
  documentation {
    mime_type = "text/markdown"
    subject   = "registry.coffee: ingest job ${each.key} failed"
    content   = <<-EOT
      An execution of the Cloud Run job `${each.key}` ended **failed** (non-zero exit after its retries, or the 240-minute timeout). For a crawl that died (an OOM kill: "The configured memory limit was reached" and signal 9 in its logs), the next attempt resumes and quarantines a roaster that killed two attempts (RUNBOOK section 7). `AlreadyStarted` in a crawl's log is only its retry declining to ask the same stores again: the cause is earlier, in the first attempt's log. First:

          gcloud run jobs executions list --job ${each.key} --region ${var.region} --limit 5

      Then the failed execution's logs (its name is in the list):

          gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="${each.key}" AND labels."run.googleapis.com/execution_name"="<execution>"' --limit 200 --freshness 1d

      A failed `build` (never retried: this is its one attempt, and every step ran): its log says which step failed. If the gate failed, no new release this week and Tuesday's site run fails without exporting. A build that passed but is held (it lost or changed more than its contracts allow) fails the execution too: look at what changed, then serve it by hand (RUNBOOK section 5.1 b). If `publish` failed before it sent the build, the build went with its machine, and a publish-only execution sends no release: fix the cause and run the build again (RUNBOOK section 5.1 f). If only egress-check failed (an IP refused on over 8% of first contacts), the release is already published: check the egress IPs, not the data. A failed `fetch-health`: the fetch-health check found a systemic fetch failure (one platform below the gate's adapter_ok_rate floor; two or more at once, which points at the image; or the run below run_ok_rate's), or couldn't run dbt. A challenged store is an ordinary failed fetch on its list, never an alert of its own. It judges whether fetches returned a catalog of about the right size, not whether the data is good. Its log's ERROR line and its job_manifests row (job fetch-health) say which, and a systemic platform's roasters are held off its list; steps for fetch-health: docs/ingestion/RUNBOOK.md, section 8. A failed `classify` (no verdict model or Anthropic key, or an API error) fails the execution too: the log names what is missing, and the build after it ran on the verdicts already stored (its verdicts_cover_catalog test says whether that release was served). A failed `publish` fails the execution in `build`, `discover` and `probe` alike (the staged files it didn't send stay staged, and the next publish from the same staging sends them; a build's release is not among them). A failed `discover`: a source recorded nothing usable (Overture's scan found no roaster, or Overpass left most states unanswered); the other source's rows are published, and its job_manifests rows (job discover) say which. Run it again later (RUNBOOK section 5.7). Steps: docs/ingestion/RUNBOOK.md, section 5.
    EOT
  }
  user_labels = {
    job = each.key
  }
  alert_strategy {
    auto_close = "604800s"
  }
  notification_channels = [google_monitoring_notification_channel.owner.id]
}

# Cloud Scheduler logs each attempt; one that couldn't start its job (a 4xx/5xx from the Cloud Run Admin API, a
# permission or deadline error) is logged at ERROR on the cloud_scheduler_job resource. Only this pipeline's entries.
resource "google_monitoring_alert_policy" "ingest_schedule_failed" {
  display_name = "registry.coffee: ingest schedule failed to start a job"
  combiner     = "OR"
  conditions {
    display_name = "Cloud Scheduler ERROR on ${var.service}-*"
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"cloud_scheduler_job\"",
        "resource.labels.job_id=~\"^${var.service}-\"",
        "severity>=ERROR",
      ])
      label_extractors = {
        job_id = "EXTRACT(resource.labels.job_id)"
      }
    }
  }
  documentation {
    mime_type = "text/markdown"
    subject   = "registry.coffee: Cloud Scheduler failed to start $${log.extracted_label.job_id}"
    content   = <<-EOT
      The Cloud Scheduler entry `$${log.extracted_label.job_id}` failed to start its Cloud Run job, so that slot didn't run. First:

          gcloud scheduler jobs describe $${log.extracted_label.job_id} --location ${var.region}

      `status` holds the error. The attempt's log: `gcloud logging read 'resource.type="cloud_scheduler_job" AND resource.labels.job_id="$${log.extracted_label.job_id}"' --limit 5 --freshness 1d`. To run the slot by hand: `gcloud run jobs execute <job> --region ${var.region}` (the job is the entry's name without `${var.service}-` and `-resume` or `-retry`, except for `${var.service}-crawl-retry`, whose job is `crawl-retry` itself). Steps: docs/ingestion/RUNBOOK.md, section 5.
    EOT
  }
  alert_strategy {
    notification_rate_limit {
      period = "300s" # each job_id has its own alert; Google caps new alerts at 2 a minute and 20 notifications a day
    }
    auto_close = "1800s"
  }
  notification_channels = [google_monitoring_notification_channel.owner.id]
}

# No "missing release" policy (no `build` success between Tue 06:17 and 12:00 UTC). Google documents no reliable way
# to alert on the absence of a weekly event:
# - a metric-absence condition (or a threshold one with EVALUATION_MISSING_DATA_ACTIVE) waits at most 23.5 hours, and
#   has no time-of-week window: on a weekly job it would be met six days out of seven;
# - a log-match condition fires on an entry that arrives, never on one that doesn't;
# - a PromQL condition gated on day_of_week()/hour() over a DELTA metric that has no points between executions isn't
#   a pattern Google documents, and an empty series would read as "no success" every Tuesday.
# What covers it instead: ingest_job_failed (a failed or timed-out build, or a failed merge/enrich-week before it),
# ingest_schedule_failed (a build slot that didn't start), and site.yml's Tuesday 11:17 run, which fails red when the
# served release isn't this week's (GitHub emails a failed scheduled run). The gap left: a paused or deleted
# Scheduler entry, which only the red Tuesday run shows.

# Email (var.email, docs/app/RUNNING.md "Email"): a message the app didn't send. Resend refusing or unreachable logs
# at ERROR (the errors policy above fires too); the day's sending cap (app/mail.py DAILY_CAP) logs at WARNING, which
# only this policy sees. Logs carry the kind of email and the user id, never an address or a link.
resource "google_monitoring_alert_policy" "email_not_sent" {
  count        = var.email ? 1 : 0
  display_name = "registry.coffee: email not sent"
  combiner     = "OR"
  conditions {
    display_name = "app.mail logged \"email not sent\""
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"cloud_run_revision\"",
        "resource.labels.service_name=\"${google_cloud_run_v2_service.app.name}\"",
        "jsonPayload.logger=\"app.mail\"",
        "severity>=WARNING",
      ])
      label_extractors = {
        kind = "EXTRACT(jsonPayload.kind)"
      }
    }
  }
  documentation {
    mime_type = "text/markdown"
    subject   = "registry.coffee: a $${log.extracted_label.kind} email wasn't sent"
    content   = <<-EOT
      The app couldn't send a `$${log.extracted_label.kind}` email. The log line says why: the daily cap ("the daily limit is reached") or Resend refusing or unreachable (with a stack trace).

          gcloud logging read 'resource.type="cloud_run_revision" AND jsonPayload.logger="app.mail"' --limit 20 --freshness 1d

      Check Resend's status page and the Emails log in its dashboard. Members aren't locked out: the owner can still make a reset link on the People screen. Steps: docs/app/RUNNING.md, "Email", "When Resend is down".
    EOT
  }
  alert_strategy {
    notification_rate_limit {
      period = "3600s" # at most one an hour: an outage would otherwise repeat on every request
    }
    auto_close = "1800s"
  }
  notification_channels = [google_monitoring_notification_channel.owner.id]
}
