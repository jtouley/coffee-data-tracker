# The weekly pipeline (docs/ingestion/DESIGN.md, design B) on Cloud Run Jobs and Cloud Scheduler: every request to a
# roaster runs here, not on GitHub Actions. Discovery and probing, one crawl job per connector, the Shopify
# parked-store retry, the weekly merge, post-load enrichment, and the build + gate + publish to the lake. GitHub
# Actions keeps CI, the site deploy (from the served release) and issue forms, none of which contacts a roaster.
# Egress is per job (local.ingest_jobs, `egress`), one of three: "shopify" (crawl-shopify and crawl-retry: Cloud NAT
# with Shopify's reserved static IP), "woo_generic" (crawl-woocommerce and crawl-generic, every pass of each: Cloud NAT
# with a second reserved static IP, never shared with Shopify's) or "default" (Cloud Run's default egress, every other
# job). Both NATs use Direct VPC egress, all traffic. crawl-shopify-default-egress is the confirmation run's control
# arm (default egress, never scheduled). Steps: docs/ingestion/RUNBOOK.md.

variable "ingest_schedule_enabled" {
  description = "Create the weekly Cloud Scheduler entries. Leave false for the confirmation run (jobs run by hand) and until the GitHub weekly workflow is switched off."
  type        = bool
  default     = false
}

variable "ingest_image" {
  description = "The ingest image every job runs, by digest: `<repo>/ingest@sha256:<digest>`. Required, and never a tag: ingestion runs one known image, and a tag such as `:latest` would be re-resolved to whatever it points at whenever a job is updated. docs/ingestion/RUNBOOK.md section 1 reads the digest of the image GitHub built for a commit and checks its provenance."
  type        = string
  default     = ""
  validation {
    condition     = can(regex("^[a-z0-9.-]+/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$", var.ingest_image))
    error_message = "ingest_image must be pinned by digest: <region>-docker.pkg.dev/<project>/<repository>/ingest@sha256:<64 hex>, in src/terraform/ci.tfvars (the one source; -var by hand overrides it for one plan). Get the digest for main's commit with docs/ingestion/verified-ingest-image.sh (docs/ingestion/RUNBOOK.md section 1). A tag such as :latest is refused."
  }
}

variable "egress_echo_url" {
  description = "A plain-text \"what is my IP\" endpoint the default-egress jobs ask (cached 60 s) to log their egress IP. Never a store."
  type        = string
  default     = "https://api.ipify.org"
}

# Required, with no default: an empty default once left every release to the rules alone, because classify skipped
# with exit 0 and nothing noticed. The build job now fails without it (classify exits non-zero, and the build's
# verdicts_cover_catalog test fails), so a plan without it stops here instead.
variable "verdict_model" {
  description = "COFFEEDATA_VERDICT_MODEL for the jobs that call Claude (the build job's coffee-or-not verdicts): the same value as the VERDICT_MODEL repository variable, e.g. \"claude-haiku-5-5\". Required."
  type        = string
  nullable    = false
  validation {
    condition     = trimspace(var.verdict_model) != ""
    error_message = "verdict_model is required (e.g. \"claude-haiku-5-5\" in terraform.tfvars): without it the build job's classify and its verdict gate fail."
  }
}

# One value for every job that calls Claude: the screen-verdicts job asks with it and the build job shows the decisions
# stored under it (screen_scores), so the two can never drift apart. Its default is the code's (screen_verdict.py
# DEFAULT_MODEL; tests/test_screen_verdict.py holds them equal).
variable "screen_verdict_model" {
  description = "COFFEEDATA_SCREEN_VERDICT_MODEL for the jobs that call Claude: the model the screen-verdicts job asks about the roaster screen's undecided places, and whose decisions the build shows in screen_scores."
  type        = string
  nullable    = false
  default     = "claude-haiku-5-5"
  validation {
    condition     = trimspace(var.screen_verdict_model) != ""
    error_message = "screen_verdict_model can't be empty: the job and the build must name the same model."
  }
}

variable "ingest_job_memory" {
  description = "Per-job memory overrides, e.g. { \"crawl-woocommerce\" = \"4Gi\" }: a job named here gets this limit instead of its default in local.ingest_jobs. With 2 vCPU, Cloud Run allows 1Gi to 8Gi."
  type        = map(string)
  default     = {}
  validation {
    # the size in MiB, from 1024 (1Gi) to 8192 (8Gi); anything else (another unit, 16Gi) fails at plan, not apply
    condition = alltrue([
      for mib in [
        for v in values(var.ingest_job_memory) : try(tonumber(regex("^([0-9]+)(Mi|Gi)$", v)[0]) * (endswith(v, "Gi") ? 1024 : 1), 0)
      ] : mib >= 1024 && mib <= 8192
    ])
    error_message = "Each value is a Cloud Run memory size from 1Gi to 8Gi (with 2 vCPU), such as 2Gi or 4096Mi."
  }
}

variable "ingest_subnet_cidr" {
  description = "The Shopify egress subnet (Direct VPC egress needs at least a /26)."
  type        = string
  default     = "10.8.0.0/26"
}

variable "woo_generic_subnet_cidr" {
  description = "The WooCommerce and generic crawls' egress subnet, in the same network as the Shopify one: at least a /26 (Direct VPC egress), not overlapping `ingest_subnet_cidr`."
  type        = string
  default     = "10.8.0.64/26"
  validation {
    condition     = can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}/[0-9]{1,2}$", var.woo_generic_subnet_cidr)) && can(cidrhost(var.woo_generic_subnet_cidr, 0)) && try(tonumber(split("/", var.woo_generic_subnet_cidr)[1]) <= 26, false)
    error_message = "woo_generic_subnet_cidr must be an IPv4 CIDR of /26 or larger (Direct VPC egress)."
  }
}

locals {
  staging = "/mnt/staging" # COFFEEDATA_STAGING: raw/ and parked/ persist here (GCS) between jobs

  # name => what it runs, its egress ("default", "shopify" or "woo_generic": local.egress_nats), whether it needs the
  # Claude key, its memory (default;
  # var.ingest_job_memory overrides it per job) and Cloud Run's retries of a failed task (max_retries).
  # Retries: 1 for every job but Shopify's unscheduled control arm, screen-verdicts, fetch-health, the merge, build,
  # publish and pull (below). A crawl that
  # dies (OOM kill, crash) is retried at once, and the retry resumes: it compacts the dead attempt's checkpoints,
  # skips the roasters already done this week, fetches the dead attempt's in-flight roasters one at a time and
  # quarantines one that killed two attempts (crashguard), and it stops inside the first attempt's window
  # (connectors._window_left), so it never overlaps the next slot. A crawl stopped by its deadline exits 0 and is
  # never retried. Shopify's, WooCommerce's and generic's crawls leave from a static IP, where a retry straight after
  # a failure would re-ask the stores that just refused. So their retry runs the pass only when the first attempt died
  # before its running row, having asked nothing (its staging mount failed: 2026-12-07 and 2026-12-21, issue #300);
  # else it stops with AlreadyStarted (connectors._refuse_restart) and the execution fails. Never set them to 1 on an
  # image without that check. The next slot covers a failed one, except that Shopify's 21:47 (crawl-retry) takes only
  # parked stores. The merge is 0 (issue #84): a retry would start over an attempt that died part-way, on its own
  # judgement. `coffeedata merge` refuses that (a latest attempt this week that failed or has no end row), so the
  # execution fails and emails the owner, who runs it again by hand once nothing is running (RUNBOOK §5.2). A merge
  # that raises writes a `failed` end row with the error; one that is killed leaves its start row alone. A second merge
  # changes no file an earlier one stored and adds only rows the lake lacks (tests/test_chain.py), but the archive
  # folder a partition's files move to is named after the merge that moved them, so a retry splits one partition's
  # archive across two folders.
  ingest_jobs = {
    # Discovery reads open datasets (OSM, then Overture), monthly and by hand (the Console, or `gcloud run jobs
    # execute discover`); probing asks stale roasters' sites which platform they run, weekly before the crawls.
    # Each source is recorded and published on its own (`--publish`), so one that fails (Overpass down) or is killed
    # never loses the other's rows; a failed source still fails the execution (exit 1), which emails the owner. The
    # probe writes each batch of results as it goes and stops starting roasters after 100 minutes, before the 09:17
    # crawls (the rest, longest-unprobed first, wait for next Monday); the publish runs whatever the probe's exit, so
    # what it probed is never left unpublished (a killed task leaves its batches staged for the next publish). Both
    # write job_manifests rows (jobs discover and probe). Cloud Run's retry of a discover attempt skips a source the
    # first attempt recorded; a probe retry skips the roasters already probed (their rows are staged).
    "discover" = {
      command = ["sh", "-c"]
      args    = ["rc=0; coffeedata discover osm overture --publish || rc=1; coffeedata publish --message \"discover\" || rc=1; exit $rc"]
      egress  = "default", claude = false, memory = "4Gi", retries = 1
    }
    "probe" = {
      command = ["sh", "-c"]
      args    = ["rc=0; coffeedata probe --stale-days 28 --deadline-min 100 || rc=1; coffeedata publish --message \"probe\" || rc=1; exit $rc"]
      egress  = "default", claude = false, memory = "2Gi", retries = 1
    }
    # Claude's decisions on the roaster screen's undecided places (screen_verdict.py): collect what finished, then send
    # what is pending, at most COFFEEDATA_SCREEN_VERDICT_WEEKLY_CAP requests a week (default 1,000), and publish the
    # rows. Its model is var.screen_verdict_model, set on the build job too (claude = true). Unscheduled: it has nothing
    # to decide until the screen job runs (the design's PR 4), and its schedule comes with the screen's. A batch it
    # can't read back, or failed results, are named and fail the execution, which emails the owner; nothing it writes
    # reaches the build's release.
    "screen-verdicts" = {
      command = ["sh", "-c"]
      args    = ["rc=0; coffeedata screen-verdicts || rc=1; coffeedata publish --message \"screen-verdicts\" || rc=1; exit $rc"]
      egress  = "default", claude = true, memory = "2Gi", retries = 0
    }
    "crawl-shopify"                = { command = ["coffeedata"], args = ["crawl", "--connector", "shopify"], egress = "shopify", claude = false, memory = "2Gi", retries = 1 }
    "crawl-shopify-default-egress" = { command = ["coffeedata"], args = ["crawl", "--connector", "shopify"], egress = "default", claude = false, memory = "2Gi", retries = 0 }
    "crawl-retry"                  = { command = ["coffeedata"], args = ["crawl-retry", "--connector", "shopify"], egress = "shopify", claude = false, memory = "2Gi", retries = 1 }
    # crawl-squarespace 8Gi, as crawl-generic: with no sitemap cap (#99), each of its 32 workers may hold a whole sitemap's URL list.
    # crawl-woocommerce 4Gi: 17,972 made-up products of 12 KB each took 2.3 GiB (2026-12-30), and a real week has about
    # 15,000.
    "crawl-squarespace"   = { command = ["coffeedata"], args = ["crawl", "--connector", "squarespace"], egress = "default", claude = false, memory = "8Gi", retries = 1 }
    "crawl-woocommerce"   = { command = ["coffeedata"], args = ["crawl", "--connector", "woocommerce"], egress = "woo_generic", claude = false, memory = "4Gi", retries = 1 }
    "crawl-square-online" = { command = ["coffeedata"], args = ["crawl", "--connector", "square_online"], egress = "default", claude = false, memory = "2Gi", retries = 1 }
    # SiteGround, which hosts many WooCommerce and generic sites, answers Cloud Run's default egress with a 202
    # `sg-captcha` challenge; the same image through a NAT IP got 200 (2026-11-02, sg-diag-nat-5wb2v). So both
    # crawls, and every pass of them (resume and evening retry: the same jobs), leave from their own NAT IP. A
    # retry on that one IP only runs a pass that never started (see Retries above).
    # 8Gi: OOM-killed at 2Gi on 2026-11-02 (about 7 min in); the owner raised it by hand (gcloud run jobs update).
    "crawl-generic" = { command = ["coffeedata"], args = ["crawl", "--connector", "generic"], egress = "woo_generic", claude = false, memory = "8Gi", retries = 1 }
    # The fetch-health check (fetchhealth.py): did each fetch return a catalog of about the right size? Polled
    # through Monday's crawl window, it runs the gate's run_ok_rate, adapter_ok_rate and suspect rules on the
    # unmerged week once a crawl attempt has ended, and writes its list (failed, empty, short) for the owner (the
    # crawl passes re-fetch it only with COFFEEDATA_DQ_REFETCH, set on no job here: off until measured,
    # eval/run_quality/README.md). It judges fetches, not the data in them. Never serves or records a build; it
    # publishes its job_manifests rows (the verdict) to the dataset after every check. Its non-zero exit (a systemic
    # fetch failure) fails the execution, which emails the owner (alerts.tf, ingest_job_failed). Retries 0: a retry would find the check done and exit 0, hiding the failure. 8Gi, as the
    # build: dbt builds the models run_completeness reads (dim_coffee, with the classifier).
    "fetch-health" = { command = ["coffeedata"], args = ["fetch-health"], egress = "default", claude = false, memory = "8Gi", retries = 0 }
    "merge"        = { command = ["coffeedata"], args = ["merge"], egress = "default", claude = false, memory = "4Gi", retries = 0 }
    "enrich-week"  = { command = ["coffeedata"], args = ["enrich-week", "--submit"], egress = "default", claude = true, memory = "2Gi", retries = 1 }
    # Verdicts, then the build and its gate; publish either way (a failed build's record too); then the egress
    # check. Every step runs whatever the ones before it did, and any step's failure fails the execution, which
    # emails the owner (alerts.tf, ingest_job_failed): a failed classify (no model or key, an API error), a failed
    # gate, a build that passed but is held (RUNBOOK §5.1 b), a failed publish (the release went with the machine;
    # RUNBOOK §5.1 f builds it again), or the egress check's non-zero exit (an IP over 8% refusals two runs in a
    # row). The build still runs after a failed classify, on the verdicts already stored: its own verdict gate decides
    # whether that release is served.
    # classify waits up to 45 minutes for the batch it submits (it used to submit and return, so the build 16 s
    # later never saw that week's verdicts). Past 45, the build uses the verdicts stored so far and the rules for the
    # versions still awaiting one, prints and records how many (builds.verdicts_in_flight), and its verdict gate
    # still judges the share; the next run collects the batch. Time: up to 90 minutes waiting for the merge and the
    # enrichment (ingest_job_after), 45 for the verdicts, then the build (about 5 minutes on 2026-11-17) and the
    # publish, inside the job's 240.
    # Retries 0: a second attempt is a second build. It takes a new build id, stamps a second release for the same
    # week with the first as its baseline, moves the served pointer and replaces marts/, so a re-run would change
    # what the first run stored and a rollback to "previous" would land on the same week. The alert tells the
    # owner, and a person re-runs the step that failed (RUNBOOK §5.1, §5.5).
    "build" = {
      command = ["sh", "-c"]
      args    = ["rc=0; coffeedata classify --wait 45 || rc=1; coffeedata build || rc=1; coffeedata publish --message \"weekly build\" || rc=1; coffeedata egress-check || rc=1; exit $rc"]
      egress  = "default", claude = true, memory = "8Gi", retries = 0
    }
    # The admin's Publish and Roll back (admin_control.tf): serve a recorded build and upload the lake. Never
    # scheduled; started only with the admin's argument override (publish-release --build ... --action ...). Its own
    # arguments only print the help. Retries 0: a failed serve is started again by the owner, and serving the same
    # build again is idempotent.
    "publish" = { command = ["coffeedata"], args = ["publish-release", "--help"], egress = "default", claude = false, memory = "4Gi", retries = 0 }
    # The admin's Pull now (admin/jobs.py `pull`): probe the places the owner flagged, then a counted crawl of each
    # storefront found, on its connector, then publish the probes. Never scheduled; started only with the admin's
    # override (`coffeedata pull --only ...`); its own arguments print the help. It leaves from WooCommerce's and
    # generic's NAT IP (SiteGround answers the default egress with a challenge), and a few stores asked once don't
    # touch Shopify's IP budget. Retries 0: the owner starts it again.
    "pull" = {
      command = ["sh", "-c"]
      args    = ["coffeedata pull --help"]
      egress  = "woo_generic", claude = false, memory = "2Gi", retries = 0
    }
  }

  # B's slots, anchored at the weekly baseline (Monday 09:17 UTC, as .github/workflows/weekly.yml): every connector's
  # job at once, each on its own instance (Shopify's on its NAT IP, WooCommerce's and generic's on theirs), then each
  # one's resume 6 h later; a third pass that evening for every connector (Shopify: crawl-retry, its parked stores, on
  # its NAT; the others: their own crawl job again, which resumes and retries every roaster without an ok fetch, on
  # that job's egress); after each, fetch-health judges the fetches that landed and lists roasters whose fetch
  # failed, came back empty or short (re-fetch is off); Tuesday merge,
  # enrichment, build. The release is stamped Monday and published
  # Tuesday, at most 8 days old (contracts/public-catalog.odcs.yaml, max_run_age_days).
  # Jobs that read the admin's decisions snapshots (a draft build: build --draft --snapshot), mounted read-only, while
  # the control plane is on (admin_control.tf). Off, the build job has no mount and no COFFEEDATA_SNAPSHOTS: the
  # weekly build reads the served build's snapshot from the lake (coffeedata cli._snapshot), and only a draft build,
  # which only the admin starts, needs the folder (it fails closed without it).
  snapshot_jobs = var.admin_control_plane ? toset(["build"]) : toset([])

  ingest_schedule = {
    "discover"                   = { job = "discover", cron = "17 3 1 * *" } # the 1st of each month
    "probe"                      = { job = "probe", cron = "17 7 * * 1" }
    "crawl-shopify"              = { job = "crawl-shopify", cron = "17 9 * * 1" }
    "crawl-shopify-resume"       = { job = "crawl-shopify", cron = "17 15 * * 1" }
    "crawl-retry"                = { job = "crawl-retry", cron = "47 21 * * 1" }
    "crawl-squarespace"          = { job = "crawl-squarespace", cron = "17 9 * * 1" }
    "crawl-squarespace-resume"   = { job = "crawl-squarespace", cron = "17 15 * * 1" }
    "crawl-woocommerce"          = { job = "crawl-woocommerce", cron = "17 9 * * 1" }
    "crawl-woocommerce-resume"   = { job = "crawl-woocommerce", cron = "17 15 * * 1" }
    "crawl-square-online"        = { job = "crawl-square-online", cron = "17 9 * * 1" }
    "crawl-square-online-resume" = { job = "crawl-square-online", cron = "17 15 * * 1" }
    "crawl-generic"              = { job = "crawl-generic", cron = "17 9 * * 1" }
    "crawl-generic-resume"       = { job = "crawl-generic", cron = "17 15 * * 1" }
    "crawl-squarespace-retry"    = { job = "crawl-squarespace", cron = "47 21 * * 1" }
    "crawl-woocommerce-retry"    = { job = "crawl-woocommerce", cron = "47 21 * * 1" }
    "crawl-square-online-retry"  = { job = "crawl-square-online", cron = "47 21 * * 1" }
    "crawl-generic-retry"        = { job = "crawl-generic", cron = "47 21 * * 1" }
    # fetch-health: every 20 minutes over Monday 10:07 (50 minutes into the first pass) to Tuesday 02:47 (after the
    # 21:47 pass's 240-minute limit, before the 03:17 merge). One entry, named after its job as every entry is
    # (alerts.tf names the job from the entry), so its hours also cover Monday 00-02 and Tuesday 10-23, when there is
    # nothing to judge: a poll with no crawl attempt ended since the last check exits in seconds. So each
    # connector's pass is judged within 20 minutes of ending.
    "fetch-health" = { job = "fetch-health", cron = "7,27,47 0-2,10-23 * * 1,2" }
    "merge"        = { job = "merge", cron = "17 3 * * 2" }
    "enrich-week"  = { job = "enrich-week", cron = "17 4 * * 2" }
    "build"        = { job = "build", cron = "17 6 * * 2" }
  }

  # The Tuesday chain (issue #84): the three jobs still start at the times above, and each of the last two first
  # checks job_manifests for the jobs before it (src/coffeedata/chain.py). job => the `job`s (comma-separated)
  # whose latest attempt this week must be `done` and published, and until when (HH:MM UTC, that day) to wait for
  # them. Past the deadline the job exits non-zero having run nothing, so its execution fails and emails the owner
  # (alerts.tf). enrich-week waits up to 90 minutes for the merge (which so has 150 from 03:17); the build job (its
  # classify, then its build) up to 90 for the merge and the enrichment, which leaves it 150 of its 240 minutes
  # (45 of them classify's wait for the week's verdicts) and ends before site.yml's 11:17. A clock time, not a duration: classify and build share the one deadline, and
  # so does Cloud Run's retry of enrich-week (the build has none). A run by hand skips the check with
  # COFFEEDATA_SKIP_PRECONDITION=<reason> (RUNBOOK §5.2).
  ingest_job_after = {
    "enrich-week" = { job = "merge", deadline_utc = "05:47" }
    "build"       = { job = "merge,enrich", deadline_utc = "07:47" }
  }
}

resource "google_project_service" "ingest_apis" {
  for_each           = toset(["compute.googleapis.com", "cloudscheduler.googleapis.com", "storage.googleapis.com"])
  service            = each.value
  disable_on_destroy = false
}

# --- Dedicated egress: one network and router; per egress, a subnet for Direct VPC egress and a Cloud NAT gateway ----
# with its own static IP. Cloud NAT translates by source subnet (a gateway serves the subnets in its list, and its
# MANUAL_ONLY IPs are its own: "NAT IP addresses can't be shared between NAT gateways", cloud.google.com/nat/quota), so
# a job's subnet decides its IP. A router holds up to 50 gateways (same page); Direct VPC egress lets any number of
# jobs share a subnet (cloud.google.com/run/docs/configuring/vpc-direct-vpc). Shopify's subnet, IP and NAT are as
# first applied; the WooCommerce/generic ones sit beside them and touch nothing of Shopify's.

resource "google_compute_network" "ingest" {
  name                    = "${var.service}-ingest"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.ingest_apis]
}

resource "google_compute_subnetwork" "shopify_egress" {
  name          = "${var.service}-shopify-egress"
  network       = google_compute_network.ingest.id
  region        = var.region
  ip_cidr_range = var.ingest_subnet_cidr
}

resource "google_compute_router" "ingest" {
  name    = "${var.service}-ingest"
  network = google_compute_network.ingest.id
  region  = var.region
}

# The one IP Shopify sees from us: a stable identity, never rotated to dodge limits.
resource "google_compute_address" "shopify_egress" {
  name         = "${var.service}-shopify-egress"
  region       = var.region
  address_type = "EXTERNAL"
  depends_on   = [google_project_service.ingest_apis]
}

resource "google_compute_router_nat" "shopify_egress" {
  name                               = "${var.service}-shopify-egress"
  router                             = google_compute_router.ingest.name
  region                             = var.region
  nat_ip_allocate_option             = "MANUAL_ONLY"
  nat_ips                            = [google_compute_address.shopify_egress.self_link]
  source_subnetwork_ip_ranges_to_nat = "LIST_OF_SUBNETWORKS"
  # The default (64 ports per VM, static) most likely ran out during arm 2: DuckDB's parallel range reads of the hf:// lake go
  # through this NAT too (Direct VPC egress, all traffic), and the job crashed with "Could not connect to server".
  # Dynamic allocation needs endpoint-independent mapping off. Mirrors the RUNBOOK's (section 3) command,
  # `gcloud compute routers nats update registry-coffee-shopify-egress --router registry-coffee-ingest
  # --region us-central1 --enable-dynamic-port-allocation --min-ports-per-vm=1024 --max-ports-per-vm=8192
  # --no-enable-endpoint-independent-mapping`, so an apply doesn't revert it. Before applying, check that the live
  # NAT has these values (RUNBOOK section 2): any drift shows in the plan.
  enable_dynamic_port_allocation      = true
  enable_endpoint_independent_mapping = false
  min_ports_per_vm                    = 1024
  max_ports_per_vm                    = 8192
  subnetwork {
    name                    = google_compute_subnetwork.shopify_egress.id
    source_ip_ranges_to_nat = ["ALL_IP_RANGES"]
  }
  log_config {
    enable = true
    filter = "ERRORS_ONLY" # port exhaustion and dropped connections
  }
}

# The second egress: the WooCommerce and generic crawls (local.ingest_jobs, egress = "woo_generic"). Same router, own
# subnet, own static IP, own gateway, so Shopify's IP never carries their traffic and theirs never carries Shopify's.
resource "google_compute_subnetwork" "woo_generic_egress" {
  name          = "${var.service}-woo-generic-egress"
  network       = google_compute_network.ingest.id
  region        = var.region
  ip_cidr_range = var.woo_generic_subnet_cidr
  lifecycle {
    # the two egress subnets share a network, so their ranges must not overlap (either's first address in the other)
    precondition {
      condition = !anytrue([
        for pair in [[var.woo_generic_subnet_cidr, var.ingest_subnet_cidr], [var.ingest_subnet_cidr, var.woo_generic_subnet_cidr]] :
        cidrsubnet("${cidrhost(pair[0], 0)}/${split("/", pair[1])[1]}", 0, 0) == cidrsubnet(pair[1], 0, 0)
      ])
      error_message = "woo_generic_subnet_cidr overlaps ingest_subnet_cidr (Shopify's egress subnet)."
    }
  }
}

# The one IP the WooCommerce and generic stores (SiteGround's among them) see from us: stable, never rotated.
resource "google_compute_address" "woo_generic_egress" {
  name         = "${var.service}-woo-generic-egress"
  region       = var.region
  address_type = "EXTERNAL"
  depends_on   = [google_project_service.ingest_apis]
}

resource "google_compute_router_nat" "woo_generic_egress" {
  name                               = "${var.service}-woo-generic-egress"
  router                             = google_compute_router.ingest.name
  region                             = var.region
  nat_ip_allocate_option             = "MANUAL_ONLY"
  nat_ips                            = [google_compute_address.woo_generic_egress.self_link]
  source_subnetwork_ip_ranges_to_nat = "LIST_OF_SUBNETWORKS"
  # The Shopify NAT's port settings, for the same reason: all traffic goes through it, the hf:// lake's parallel range
  # reads too, and 64 static ports per VM most likely ran out on Shopify's (arm 2). Dynamic allocation needs
  # endpoint-independent mapping off.
  enable_dynamic_port_allocation      = true
  enable_endpoint_independent_mapping = false
  min_ports_per_vm                    = 1024
  max_ports_per_vm                    = 8192
  subnetwork {
    name                    = google_compute_subnetwork.woo_generic_egress.id
    source_ip_ranges_to_nat = ["ALL_IP_RANGES"]
  }
  log_config {
    enable = true
    filter = "ERRORS_ONLY" # port exhaustion and dropped connections
  }
}

locals {
  # A job's egress => the subnet its Direct VPC egress uses and the IP it leaves from. "default" has neither: Cloud
  # Run's default egress, looked up through var.egress_echo_url.
  egress_nats = {
    "default"     = { subnet = null, ip = null }
    "shopify"     = { subnet = google_compute_subnetwork.shopify_egress.id, ip = google_compute_address.shopify_egress.address }
    "woo_generic" = { subnet = google_compute_subnetwork.woo_generic_egress.id, ip = google_compute_address.woo_generic_egress.address }
  }
}

# --- Where raw/ and parked/ live between jobs (never published to HF; the merge moves raw/ to archive/) ------------

resource "google_storage_bucket" "ingest_staging" {
  name                        = "${var.project_id}-ingest-staging"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  depends_on                  = [google_project_service.ingest_apis]

  # The merge moves each merged connector partition to archive/raw/... (connectors.archive), which nothing reads:
  # kept 30 days to recover a week from (RUNBOOK §5), then deleted. An object's age counts from its creation, and
  # GCSFuse renames by copy and delete, so the 30 days start at the merge. Nothing outside archive/ is touched.
  lifecycle_rule {
    condition {
      age            = 30
      matches_prefix = ["archive/"]
    }
    action {
      type = "Delete"
    }
  }
}

# --- The account the jobs run as, and the one Cloud Scheduler calls them with --------------------------------------

resource "google_service_account" "ingest" {
  account_id   = "${var.service}-ingest"
  display_name = "registry.coffee ingestion jobs (runtime)"
}

resource "google_service_account" "ingest_scheduler" {
  account_id   = "${var.service}-ingest-sched"
  display_name = "registry.coffee ingestion schedule (runs the jobs)"
}

resource "google_storage_bucket_iam_member" "ingest_staging" {
  bucket = google_storage_bucket.ingest_staging.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.ingest.email}"
}

# The existing secrets (secrets.tf), by name; Terraform never holds their values. Least privilege: HF_TOKEN and
# ANTHROPIC_API_KEY only.
resource "google_secret_manager_secret_iam_member" "ingest" {
  for_each  = toset(["HF_TOKEN", "ANTHROPIC_API_KEY"])
  secret_id = google_secret_manager_secret.app[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ingest.email}"
}

# --- The jobs ----------------------------------------------------------------------------------------------------

resource "google_cloud_run_v2_job" "ingest" {
  for_each            = local.ingest_jobs
  name                = each.key
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = google_service_account.ingest.email
      timeout         = "14400s" # 240 min, the limit every design was held to
      # local.ingest_jobs says why, job by job (a crawl's deadline exits 0, never retried; the build is never retried).
      max_retries = each.value.retries

      dynamic "vpc_access" {
        for_each = each.value.egress == "default" ? [] : [local.egress_nats[each.value.egress]]
        content {
          network_interfaces {
            network    = google_compute_network.ingest.id
            subnetwork = vpc_access.value.subnet # the subnet picks the NAT, and so the IP
          }
          egress = "ALL_TRAFFIC" # every request, robots.txt included, leaves from the NAT IP
        }
      }

      volumes {
        name = "staging"
        gcs {
          bucket    = google_storage_bucket.ingest_staging.name
          read_only = false
        }
      }

      dynamic "volumes" {
        for_each = contains(local.snapshot_jobs, each.key) ? module.admin_control[*].snapshots_bucket : []
        content {
          name = "snapshots"
          gcs {
            bucket    = volumes.value
            read_only = true
          }
        }
      }

      containers {
        image   = var.ingest_image
        command = each.value.command
        args    = each.value.args
        resources {
          limits = {
            cpu    = "2"
            memory = lookup(var.ingest_job_memory, each.key, each.value.memory)
          }
        }
        volume_mounts {
          name       = "staging"
          mount_path = local.staging
        }
        dynamic "volume_mounts" {
          for_each = contains(local.snapshot_jobs, each.key) ? ["/mnt/snapshots"] : []
          content {
            name       = "snapshots"
            mount_path = volume_mounts.value
          }
        }
        dynamic "env" {
          for_each = contains(local.snapshot_jobs, each.key) ? ["/mnt/snapshots"] : []
          content {
            name  = "COFFEEDATA_SNAPSHOTS" # coffeedata.decisions reads snapshots/<id>.json here
            value = env.value
          }
        }
        env {
          name  = "COFFEEDATA_STAGING"
          value = local.staging
        }
        env {
          # recorded in job_manifests.detail.egress: "dedicated" for either NAT (the IP, in egress_ips, says which)
          name  = "COFFEEDATA_EGRESS_MODE"
          value = each.value.egress == "default" ? "default" : "dedicated"
        }
        # A NAT IP is known in advance; default egress is looked up (and may change between connections).
        env {
          name  = each.value.egress == "default" ? "COFFEEDATA_EGRESS_ECHO_URL" : "COFFEEDATA_EGRESS_IP"
          value = each.value.egress == "default" ? var.egress_echo_url : local.egress_nats[each.value.egress].ip
        }
        env {
          name = "HF_TOKEN"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.app["HF_TOKEN"].secret_id
              version = "latest"
            }
          }
        }
        dynamic "env" {
          for_each = each.value.claude ? [var.verdict_model] : []
          content {
            name  = "COFFEEDATA_VERDICT_MODEL"
            value = env.value
          }
        }
        dynamic "env" {
          for_each = each.value.claude ? [var.screen_verdict_model] : []
          content {
            name  = "COFFEEDATA_SCREEN_VERDICT_MODEL"
            value = env.value
          }
        }
        dynamic "env" {
          for_each = each.value.claude ? ["ANTHROPIC_API_KEY"] : []
          content {
            name = env.value
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.app[env.value].secret_id
                version = "latest"
              }
            }
          }
        }
        # The Tuesday chain's precondition (local.ingest_job_after): only the jobs named there get these.
        # Last in the list, so a plan adds them without shifting the entries above.
        dynamic "env" {
          for_each = [for job, after in local.ingest_job_after : after if job == each.key]
          content {
            name  = "COFFEEDATA_AFTER_JOB"
            value = env.value.job
          }
        }
        dynamic "env" {
          for_each = [for job, after in local.ingest_job_after : after if job == each.key]
          content {
            name  = "COFFEEDATA_AFTER_DEADLINE_UTC"
            value = env.value.deadline_utc
          }
        }
        # The image this job is configured with, by digest: the build records it (builds.configured_image). It is
        # what Terraform set, not proof of what ran (git_sha is). Last, so a plan adds it without shifting the rest.
        env {
          name  = "COFFEEDATA_INGEST_IMAGE"
          value = var.ingest_image
        }
      }
    }
  }

  lifecycle {
    # `gcloud run jobs update` (e.g. the hand-set --max-retries 0) stamps these; they are not configuration.
    ignore_changes = [client, client_version]
    # a misspelt egress (one local.egress_nats does not know) fails the plan with this message
    precondition {
      condition     = contains(keys(local.egress_nats), each.value.egress)
      error_message = "A job's egress in local.ingest_jobs must be \"default\", \"shopify\" or \"woo_generic\"."
    }
    # likewise a misspelt job in local.ingest_job_after: that job would run with no precondition
    precondition {
      condition     = length(setsubtract(keys(local.ingest_job_after), keys(local.ingest_jobs))) == 0
      error_message = "local.ingest_job_after names a job that isn't in local.ingest_jobs."
    }
    # a misspelt job name in var.ingest_job_memory would otherwise be ignored by lookup() above, silently
    precondition {
      condition     = length(setsubtract(keys(var.ingest_job_memory), keys(local.ingest_jobs))) == 0
      error_message = "var.ingest_job_memory names a job that isn't in local.ingest_jobs (a misspelt job name?)."
    }
  }

  depends_on = [
    google_secret_manager_secret_iam_member.ingest,
    google_storage_bucket_iam_member.ingest_staging,
    google_compute_router_nat.shopify_egress,
    google_compute_router_nat.woo_generic_egress,
    module.admin_control, # the ingest account's read of the snapshots, while the control plane is on
  ]
}

resource "google_cloud_run_v2_job_iam_member" "scheduler" {
  for_each = google_cloud_run_v2_job.ingest
  name     = each.value.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.ingest_scheduler.email}"
}

# --- The weekly schedule (off for the confirmation run) ----------------------------------------------------------

resource "google_cloud_scheduler_job" "ingest" {
  for_each         = { for k, v in local.ingest_schedule : k => v if var.ingest_schedule_enabled }
  name             = "${var.service}-${each.key}"
  region           = var.region
  schedule         = each.value.cron
  time_zone        = "Etc/UTC"
  attempt_deadline = "60s"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.ingest[each.value.job].name}:run"
    oauth_token {
      service_account_email = google_service_account.ingest_scheduler.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
  depends_on = [google_cloud_run_v2_job_iam_member.scheduler]
}

# --- Outputs -----------------------------------------------------------------------------------------------------

output "shopify_egress_ip" {
  description = "The one static IP crawl-shopify and crawl-retry leave from (for Shopify's form and Support)."
  value       = google_compute_address.shopify_egress.address
}

output "woo_generic_egress_ip" {
  description = "The one static IP crawl-woocommerce and crawl-generic leave from, every pass (for a host's allowlist or support)."
  value       = google_compute_address.woo_generic_egress.address
}

output "ingest_jobs" {
  description = "The ingestion Cloud Run job names."
  value       = sort([for j in google_cloud_run_v2_job.ingest : j.name])
}

output "ingest_image" {
  description = "The image every ingest job runs, by digest."
  value       = var.ingest_image
}

output "ingest_staging_bucket" {
  description = "The bucket mounted at COFFEEDATA_STAGING (raw/ and parked/ between jobs)."
  value       = google_storage_bucket.ingest_staging.name
}
