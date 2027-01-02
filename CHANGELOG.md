# Changelog

Notable changes to the code are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the code is versioned with
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Each release is a `v`-prefixed git tag, such as
`v0.1.0`, and the version in `pyproject.toml`.

The weekly data releases are versioned separately, by `release_run_date` and `release_build_id` (see
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#the-weekly-run)). They aren't code releases and aren't listed here.

## [Unreleased]

These entries are 0.1.0, not tagged yet. When `v0.1.0` is tagged, this heading becomes `## [0.1.0] - YYYY-MM-DD`
and a new `## [Unreleased]` section goes above it.

The first release: the rebuild from PR #9 onward. Earlier history (2024, PRs #1–#5) is the GCP version, at commit
`92f74da`.

### Added

- Self-healing pipelines, `coffeedata heal` (docs/HEAL.md): a failed run's errors become incidents (fingerprints, a
  fuzzy match, an optional LLM tiebreak, error storms), and a policy sends crawler refusals, credentials and floors to
  a person. A fix incident is reproduced in a git worktree with a private lake copy and no secrets, fixed by headless
  Claude Code, and then has to pass a deterministic gate (forbidden paths and lines, deleted tests, size, isolation),
  a fresh re-run with no new failures, a read-only reviewer and a facts-only approver. It ships as a local branch or a
  draft PR, and every attempt writes a guide that the next fix reads.
- Browse and research follow-ups: top-level `Origins`, `Roasters`, and `Research` links in the nav when present in a
  release (with exact-page vs active-section `aria-current`), pre-filtered `/catalog/?...` deep links hydrated via
  `URLSearchParams` and synced with `replaceState`, a plain `404.html` with root-relative recovery links, anonymous
  usage counting (`browse` and `research` surfaces) with click-out markers on generated pages, and a `<main>` landmark
  and sample-aligned wording on the home page.
- Pages for a coffee origin, an origin and process, a process, a roast, a flavor, and the roasters of a state and
  a city, with a hub for each kind (`/origins/`, `/processes/`, `/roasts/`, `/flavors/`, `/roasters/`), and three price reports under `/research/` (`browse.py`, `research.py`). They are generated from the served release with
  the site's own definitions of what is in stock and what is a single origin, exist only where there are enough
  coffees, and are in `sitemap.xml`. The home page and the catalog link the hubs and
  the reports. `catalog.json` is unchanged.
- Add many roasters at once: the "Add several roasters" form, or `coffeedata add-roaster --list <file>`, takes one
  roaster a line. A list with a line that can't be used adds nothing. Neither this nor the one-roaster form fetches the
  site of a roaster that opted out. The forms ignore the footer Claude Code adds to an issue it opens.
  A list's sites are asked at Shopify's pace, and a listed roaster whose shop has never answered is asked again.
- A smoke test before each deploy takes traffic (`coffeedata.live_smoke`, deploy.yml): the app's and the admin's new
  revisions are deployed with no traffic and a tag of the run's own, checked signed out at the tag's URL (the app's
  health, sign-in and join pages, its sign-in gate on a page, an unknown path and the API, and its stylesheet; the
  admin's sign-in page), and only then given the traffic. The live domain is checked next, and a failure moves the
  traffic back, as does any error after the move. Pinned traffic stays pinned. The serving revision is tagged `held`
  before each deploy, so a failed or stopped run leaves a hold the next passing deploy lifts (RUNNING.md, "A failed
  smoke test"); a failed revision loses its tag and public URL. No new permission.
- A smoke test after each GitHub Pages deploy (`site.yml`, `weekly.yml`: the `smoke` job). registry.coffee's home,
  catalog and privacy pages, `catalog/catalog.json` and the 404 must answer with their status and content, past the
  CDN's cache (a new query on every try); the catalog page and download must match the build just deployed (its data
  key, release build id and one of its coffees). A build whose expectations can't be read fails the smoke job. Pages
  has no traffic to move: a failure fails the run, and runbook/github-pages.md ("When the smoke test fails") says how
  to put the previous site back.
- The roaster screen's Claude stage (`coffeedata screen-verdicts`, `screen_verdict.py`): places the rules leave
  undecided (review without a reseller doubt) are sent, from their stored evidence only, through Message Batches with
  the coffee verdicts' key, and Claude answers `roaster_online`, `not_roaster` or `unsure` with one sentence. The
  decisions are raw, private rows (`screen_verdict_batches`, `screen_verdicts`; screen contract 1.1.0), keyed by the
  model and the prompt's version, and shown in the ops table `screen_scores` (ops contract 1.4.0) without changing a
  tier: Suggested stays the rules' until the sealed evaluation (`eval/roaster_screen/README.md`). The scraped text is
  fenced as untrusted data. At most 1,000 requests a week, retries included (`COFFEEDATA_SCREEN_VERDICT_WEEKLY_CAP`),
  and a place that failed three times is asked no more. A batch that can't be read back, or errored, expired or
  canceled results, are named and fail the command. The job is defined in Terraform, unscheduled, and one variable
  (`screen_verdict_model`) sets its model and the build's.
- The roaster screen stops at a refusal (#208's review), as the probe does (#255): a challenge on any status, a 429
  or 430, or a 5xx with a `Retry-After`, on the catalog API or the home page is recorded (refusal `http_429`,
  `http_430` or `challenge`, counted by the breaker; a 5xx pause is its `http_<code>`) and nothing more is asked of
  the host. A plain 5xx is not a refusal: the screen still asks `www.` and the next API, and with nothing read the
  row is the 5xx (retried after 28 days). The probe now also counts a 5xx with a `Retry-After` as a pause: recorded as its own status, `pause_<code>`, and,
  like `http_429` and `http_430`, not counted as probed (registry, `int_roaster_state`), so the place is asked again
  next run. A home page that timed out, a spent request cap or our own error is no answer (`timeout`,
  `budget_spent`, `error`: retried after 28 days), never a dead site. A robots.txt rule against a guessed API path no
  longer refuses the whole site. A flush that fails halfway retries only what wasn't written, and `stg_screens`
  keeps one row per `screen_id`.
- The roaster screen's rules, provisional (the design's PR 3): `screen_rules.py` turns a screen's first page and
  home page into features and a tier (suggested, review, dropped, not_screened), and dbt derives them
  (`int_screen_products`, `int_screen_home`, `int_screen_features`, and the ops table `screen_scores`, ops contract
  1.3.0). Nothing shows the tier to anyone. Measured on train and validation only, against #130's stored evidence
  (`eval/roaster_screen/README.md`): below the ship bar, with no sealed test yet.
- The roaster screen's job, record-only (the design's PR 2, `docs/design/roaster-screen.md`): `coffeedata screen
  --state <ST>` asks each due discovery candidate's robots.txt, home page and first page of products (Shopify or
  WooCommerce), at most 6 requests a place, and writes two raw, append-only, private tables, `screens` and
  `screen_products` (internal contract `screen` 1.0.0; dbt `stg_screens`, `stg_screen_products`). It decides nothing
  and adds nothing to the registry. The probe's home and API steps moved into `discover._home` and `discover._api`
  with its requests and rows unchanged. A run stops, and exits non-zero, when more than 8% of its places refuse it
  (a provisional threshold). No job or schedule is defined yet: nothing runs.
- A failed Terraform step in the apply workflow says why, as far as an allow-list can: for each error, a reason
  from a fixed list (403 permission denied, 404 not found, 409 already exists, 400 invalid argument, quota, 5xx) and
  the denied permission's name, with what to do about it (`scripts/tf_error_reasons.py`). Nothing else from
  Terraform's messages is shown, as before.
- A weekly check that usage events arrive (`.github/workflows/usage-health.yml`, Tuesdays): `coffeedata usage-build
  --alerts-out` reads the private usage dataset's event file names and builds the usage reports, and `coffeedata
  triage usage` opens `prod:usage-events` (nothing stored, or nothing for three days), `prod:usage-search-text` or
  `pipeline:usage-health` (the check couldn't judge) triage issues. Statuses, one date and pattern counts only.
- The usage collector's log says whether it is receiving anything: one `usage flush` line per window in which any
  request arrived (requests, refused by reason, events accepted, rejected by reason, published, waiting, and the
  error's type when a write or publish failed), a `usage start` line per instance (whether it can publish) and a
  `usage shutdown` line (what the last flush published, what was lost and why, the instance's totals; every accepted
  event not published counts as lost, a flush that ran out of time included). "Nobody came"
  and "everything was refused or lost" no longer read the same; `docs/app/RUNNING.md`, "Reading the collector's log".
- Anonymous usage counting, page side (the analytics design's PRs 4 and 5): registry.coffee's pages send a
  `page_view`, the catalog its settled `search` and `filter_state`, and every link out to a roaster a `click_out`;
  the app sends its bag-screen catalog search and the coffee page's Shop click. Events wait in memory and leave on a
  click out or when the page is hidden, by `fetch` without credentials to the collector's address in
  `config/usage.toml` (the only new CSP origin, added only once that is set; until then nothing is sent); nothing is
  stored in the browser, no id is made, and nothing is sent with Global Privacy Control or Do Not Track. Links out carry `utm_source=registry.coffee&utm_medium=referral` (`coffeedata/beacon.py`);
  `catalog.json` keeps the roasters' links as they are. The privacy policy says what is counted.
- Crawl recovery after the 2026-11-16 run: unreachable roasters are probed again on a 7/14/28-day backoff (failed
  probes and failed crawl runs since the last ok probe both count); requests that got no HTTP response are recorded
  with their phase (`fetches.transport_errors`); an unreachable robots.txt may be stood in for by the site's own
  copy from the last 30 days (`fetches.robots`, `probes.robots`), followed exactly. Raw contract 1.7.0.

- A usage collector (the analytics design, PRs 1 and 2): `app/usage.py`, its own Cloud Run service at Cloud Run's
  deterministic run.app address (`src/terraform/usage.tf`; `config/usage.toml` holds it for the page scripts), never
  the app. `POST /e` answers every request with an empty 204; it takes at most 4 KB and 20 events, refuses any event
  its strict schema doesn't name (`app/usage_events.py`; the wire format is
  `contracts/internal/usage-wire.schema.json`), drops Global Privacy Control and Do Not Track, foreign origins, more
  than 600 events a minute or 10,000 a day per masked prefix and 6,000 a minute or 200,000 a day per instance, and
  flags known bots. The caller's IP is masked to IPv4 /24 or IPv6 /40 before anything is kept (no prefix for private
  or link-local addresses); a referrer is cut to its host; the user agent becomes the bot flag; cookies and every
  other header are never read; filter values refuse anything shaped like an email, phone or card number. Events go to
  the private dataset `jtouley/coffee-usage` (`Lake.usage()`, table `usage_events`,
  `events/day=YYYY-MM-DD/batch=<id>.parquet`) at most once a minute, inside the request that finds 200 waiting or the
  oldest 15 minutes old, and at shutdown within 8 seconds; memory and unpublished staging are capped, and what's lost
  is counted. Its log holds counts only, at WARNING when a limit dropped events and ERROR when events were lost, which
  the new "usage events dropped or lost" alert emails; Terraform excludes Cloud Run's request log for it. Terraform
  deploys it, like the ingest jobs: the service runs `usage_image`, the app's attested image from main pinned by
  digest in `ci.tfvars` (a PR bumps it), and `deploy.yml` tags that digest so the registry keeps it. The service
  waits for `usage_enabled` (off) until the apply account holds the grants `src/terraform/bootstrap/iam.tf` now lists
  (docs/app/RUNNING.md, "Usage"). Internal contract `usage` 1.0.0. The page scripts and the dbt models are separate
  PRs.

- The crawl success SLO is measured (#96): more than 99% of the known roasters fetched ok in each weekly run, as
  one aggregate over every connector. dbt's `int_crawl_slo_roasters` holds the definition: the scheduled weekly
  runs only (a Monday with a full manifest, or from before manifests), each judged on what it stored (the roasters
  its manifests listed or it tried, plus those earlier runs listed that it gave up on; closed and quarantined
  stores count against it). `mart_crawl_slo` has the share per run and platform with its Wilson 95% interval, the
  burn rate and the error budget over the four runs ending at each run. Both are counted from the stored runs
  alone, so the same raw builds the same rows and an older run rebuilt gives its numbers again. They are report
  only, built after the gate; `mart_crawl_slo_profile` is recorded in the builds table, and the production health
  check warns on it under a new rule, `crawl-slo` (`config/prod_health.toml`; docs/TRIAGE.md, "The crawl success
  SLO"). No gate reads it, and the 90% floor is unchanged. New staging model `stg_run_manifests`, and
  `stg_registry.opted_out_at`.

- Chains leave the public data. A roaster is a chain when it has more than 20 stores (dbt var
  `chain_store_threshold`; the store count is the registry's `locations`, from discovery's Overture scan), unless
  `config/seeds/chain_overrides.csv` decides otherwise, either way, with a reason. `int_roaster_state.is_chain` decides
  it; a chain is still crawled and stays in the lake and the internal marts, and `public_roaster` leaves it out, so
  its coffees, price events and market counts leave every public table, the site, the public dataset and the
  shares (`public_market_weekly` no longer counts them). The seed's `is_chain` column is gone: its four curated
  chains whose count is 20 or fewer are overrides now. Public contract 3.1.0 adds the error rule
  `public_tables_have_no_chain`.

- One store, one roaster: a roaster_id whose site resolves to another roaster's store (the same host, any case,
  without www/shop/store; never a parked, shortener, directory or platform host, `config/seeds/shared_hosts.csv`) is an
  alias (`dim_roaster.status`, `canonical_roaster_id`), never crawled, never in `dim_coffee`, `fct_price_event` or
  the public tables; a hand-checked `alias_of` in `config/roasters.csv` covers a rebrand that doesn't redirect. The
  grouping never reads the crawl status and the canonical id is sticky (an opt-out, then a publishable id, then the
  one read first), so an outage never splits a store. The rule is written once (`dbt/macros/roaster_alias.sql`),
  for dbt and the crawl. The probe job lists the domains that became aliases. The site's coverage table counts
  aliases on a row of their own. Public contract 2.6.0 adds the error rule
  `public_roasters_unique_by_host`. Measured in `eval/roaster_dedup`.

- Triage alerts (docs/TRIAGE.md). A failed accuracy floor names the eval, the set, the value and the floor (and
  the Wilson interval for a count); on main and in eval-floors it opens or updates one `eval-regression` issue per
  eval and closes it on recovery. `prod-health.yml` judges each served release's per-rule fill and abstain rates,
  week-over-week shift, volume and build record against `config/prod_health.toml`, whose bounds come from the
  release history and carry a severity, and keeps a `prod-health` issue per rule the same way. Alerts never block
  the pipeline.

- Data-quality rules, all warn only and measured on held-out data in `eval/dq`: per-adapter volume bands
  (`adapter_volume_in_band`), near-duplicate roasters, price per 100 g outliers within origin and process, and
  cross-table reconciliation (`public_tables_reconcile`; `release_changes` / `release_changes_explained` against the
  served release, with per-reason release notes printed by `coffeedata build` and recorded in `builds`).

- **Catalog pipeline.** A weekly catalog of US specialty roasters on an immutable Parquet lake, modeled with dbt and
  DuckDB, with roaster discovery from Overture Maps and OpenStreetMap (#9). The catalog is derived in dbt from the
  raw lake, with a measured coffee classifier (#30). Every page of a Shopify catalog is fetched, and coffees are
  marked available, sold out or archived (#33). Square Online stores behind Weebly sites and square.site links are
  read (#11). Wholesale listings stay in the data but out of what people browse (#37). Origins are found by
  context, not by first mention (#41). Ingestion redesigned for Cloud Run: ELT, with one job per connector, a
  weekly build and a dedicated egress IP for Shopify stores; the public contract goes to 2.2.0, and a fetch that
  read only part of a catalog no longer delists or removes a coffee (#68).
- **Crawling etiquette.** One rate limit shared across all Shopify stores (#39). Nothing is fetched from a host
  whose `robots.txt` can't be fetched (#45). Robots rules and rate limits are checked on every redirect hop (#56).
- **Trusted weekly releases.** Run quality and completeness gates, rollback, and ODCS and ODPS contracts (#36).
  Lineage metadata: fetch diagnostics, run manifests, a serving log, the build environment and payload hashes
  (#40). dbt staging tables and unit tests (#49). Run gates calibrated on real data, with per-adapter floors and
  anomaly bands (#52). A warning when the coverage numbers in the listing copy drift from the build (#79).
  Warn-only bands on the filled shares of origin, process, roast level and price, and on the share of the catalog
  seen in the run; invariants, a single release and freshness checked on the public tables, and run-manifest modes
  checked in dbt; public contract 2.3.0 lists the new release rules (#82).
- **Shot-logging app.** Data model and shot logging (#13); sign-in and security headers (#15);
  invites, reset codes, equipment and switching gear (#16); bag capture with Claude reading the label (#17); the
  coffee page, History, Correct and Retract, and `mart_bag` (#18); offline pages and queued photos (#20); layout,
  haptics, dark mode and empty states (#21). Confirmed saves and bag editing (#38). Switching between open bags
  (#53), shots outside the traditional espresso window (#54) and catalog search to correct a bag's coffee (#55).
- **Public site** at registry.coffee: a launch page and runbook (#19), then beta entry points and one visual system
  (#35). Findable: schema.org Dataset JSON-LD, robots.txt and sitemap.xml, only public roasters on the site,
  and self-describing releases (manifest, licence text, `release-<run date>` tags on Hugging Face) (#89).
- **Deployment.** The app on Cloud Run with Terraform, JSON logs and alerts (#24), an uptime check (#32), and
  hardening of the single instance against request bursts (#34).
- **Snowflake.** A dry run for `load-snowflake --migrate` (#43).
- **Data licence and citation.** The public dataset is CDLA-Permissive-2.0
  (`licenses/CDLA-Permissive-2.0.txt`, outside the root so GitHub still shows the code's MIT); the code stays MIT.
  `CITATION.cff`, and public contract 2.2.2 (documentation only): licence, servers, team, tags and units, with
  the product's input ports (#88).
- **Development.** Pre-commit hooks and ruff formatting (#10). `CLAUDE.md`: heuristic and model changes are
  measured on held-out data (#42), with the effort scaled to the size of the change (#48).
- **Fetch health.** `coffeedata fetch-health` checks, shortly after each of Monday's crawl passes and before the
  merge, whether each roaster's fetch returned a catalog of about the right size. It runs the gate's `run_ok_rate`,
  `adapter_ok_rate` and suspect-run rules on the unmerged week and lists the roasters whose fetch failed, came back
  empty or came back far smaller than usual, each with the named gate rule that gave its reason. It judges fetches,
  not data: it doesn't look at prices or at which products came back. Partial fetches and quarantined stores are
  listed apart, never as failures; a challenged store is an ordinary failed fetch, listed with its edge when known
  (SiteGround, Cloudflare). A platform-wide failure, or two at once (the image), emails the owner once a week per
  finding. It never serves or records a build; it publishes only its own job rows, the verdict.
  Re-fetching the listed roasters ships off, behind one setting (`COFFEEDATA_DQ_REFETCH`, unset): off, `crawl` and
  `crawl-retry` never read the list and the week's output is unchanged (0 products). Turning it on would change
  which batch counts for up to 346 products a week, so it needs the full evaluation first
  (`eval/run_quality/README.md`) (#93).

- **Reproducible releases.** Every build records each release table's row count and an order-independent content
  hash (`builds` rows of kind `table_hash`; the per-build `release_build_id` is left out), and
  `coffeedata build-hashes [ID] [--against ID] [--verify]` prints them, compares two builds' and re-hashes a
  release's files, exiting 1 on a difference. `tests/test_reproducible.py` builds a fixture lake twice through
  `coffeedata build`, the second time with every file's rows and every folder's files in reverse order, and
  compares every model table row for row; the second build runs in another time zone, and dbt's session is now
  pinned to UTC (`dbt/profiles.yml`), as production already ran. `docs/ingestion/RUNBOOK.md` §5.6 says how to
  rebuild a served release from raw at its commit and compare its hashes.

### Changed

- **covenant writes the seven dbt models that call our Python rules,** from `transform` in their contracts. The rows are the
  same. The rules' functions stand beside the rules, in `products`, `bag_weight`, `screen_rules`, `screen_verdict` and
  `importers`, and each column's type stands in its contract alone.
- **[covenant](https://github.com/jtouley/covenant) writes the generated dbt models and runs the code gates,** in place of
  `src/coffeedata/dbt_codegen.py` and four hooks. It is a development tool: no image has it. The same tables come out,
  row by row. Nine tests have other names (`odcs__*__enum_*`, `unique_key_*`), eight internal contracts a new minor
  version, since they name the files their rules are in, and `make contracts` still regenerates everything.
- **A figure on half a cent goes up,** as it is written, and no longer by how a DOUBLE stores it: 13.01 for 200 g is
  6.505 per 100 g, which is 6.51 now and was 6.50. That holds for `price_per_100g`, the market's median, p10 and p90
  (public-catalog contract 3.8.0, marts 1.3.0), and the ratios and averages of `fct_shot`, `mart_bag`, `mart_dial_in`
  and `mart_crawl_slo` (macro `covenant_round`). Such a figure moves by one step of its last digit, once.
  `release_changes` calls the market cells it moves unexplained in the first build, a warning; the build is served.
  It takes back what DuckDB 2.0.1 did to a half cent, below.
- **Python 3.13 and DuckDB 2.0.1 everywhere,** with dbt-core 1.12.8, dbt-duckdb 1.12.0, pyarrow 27 and
  huggingface-hub 2.8. DuckDB 2.0.1 rounds a half cent by the number's exact stored value, where 2.0.0 mostly rounded
  it as written: 6.795 is now 6.79 and was 6.80. On the lake of 2026-12-22 that moves one price in `public_coffee`
  and 25 figures in 22 rows of `public_market_weekly` by one cent. `release_changes` calls those 22 rows unexplained,
  once. Python 3.13 also refuses a certificate that names no Authority Key Identifier; the crawler still reads a store
  that has one, and still refuses a wrong name or an unknown issuer.
- **The Shopify crawl goes at half its pace, and stops for 14 minutes on an edge's challenge.** On 2026-12-07, at
  3 requests/s, Cloudflare in front of Shopify answered 429 + `cf-mitigated: challenge` from 10 minutes in, for
  ~10 minutes, and 114 stores' robots.txt were refused. `SHOPIFY_RPS` is 1.5 (about 29 minutes for 1,200 stores),
  a precaution rather than a measured threshold (Shopify staff tie challenges to shared-IP reputation). A
  challenge from any Shopify store now stops every Shopify request for `CHALLENGE_PAUSE` (840 s) and halves the
  pace for the rest of the run, down to the limiter's floor, in every Shopify pass: the crawl, its resume slot and
  crawl-retry. A pause that would end past the run's deadline isn't waited out, and it restarts the limiter's
  give-up clock. Shopify only (`Connector.challenge_pause`): Squarespace's and the screen's limiters are unchanged.
  A challenged Shopify catalog page is a refusal, as a challenged robots.txt already was: no longer backed off and
  asked again; the pages read before it are kept as a partial fetch.
- **The Shopify limiter's `cooldowns` stat no longer counts challenges.** A challenge's pause adds to the new
  `challenge_pauses` (and `challenges` counts the challenged responses), in `job_manifests.detail`'s
  `shopify_limiter` and `limiters`. A week-over-week `cooldowns` comparison drops across this change.
- **Origin countries are ISO 3166-1.** `origin_country` in dim_coffee and the public tables is the ISO English short
  name, with `origin_country_code` (alpha-2) beside it; the captured spelling stays in the lake and in
  `dim_coffee.origin_country_raw`. A versioned seed (`config/seeds/origin_country_iso.csv`, source and version in its
  YAML) maps each captured spelling; a list of several origins, a continent or New Guinea has no country; a new
  spelling is published with no country and warns (`origin_countries_are_mapped`), opening a triage issue. The 2026-11-09 release's 52 market origins for about 46
  countries become 45. Puerto Rico is its own country, "New Guinea" no longer reads as Guinea, and a country inside a
  list of places ("customers in New York, Puerto Rico, and El Paso") is no longer read as the origin. Public contract
  3.0.0. Measured over the full census of 149 spellings in `eval/origin_iso`: all agree with the settled labels, 0
  wrong. dbt also gives each origin a display name (`origin_country_display`): a common name such as Tanzania,
  Vietnam or DR Congo by default, or the ISO name with the dbt var `origin_names: iso`; the site shows it.

- The weekly merge keeps each connector partition it merged for 30 days instead of deleting it: the files it read
  move, unchanged, to `archive/raw/connector=<c>/run_date=<week>/merge=<batch>/` in the staging bucket, where nothing
  else reads, and a lifecycle rule on the bucket deletes `archive/` objects 30 days after the merge. The RUNBOOK
  says how to recover a week from it.
- The weekly crawl runs on Cloud Run instead of a GitHub Actions schedule. The `weekly` workflow stays as a manual
  fallback. The crawl runs on Monday, and the `site` workflow publishes the site, the public export and the
  Snowflake load on Tuesday (#74).
- Crawl hardening (#91). A roaster that kills its crawl (an OOM kill, a segfault, an uncaught error) no longer
  kills every resume: each crawl records the roasters in flight, the next attempt fetches a dead attempt's
  in-flight roasters one at a time, and a roaster in flight in two dead attempts is quarantined for the week with a
  new fetch status, `crashed` (raw contract 1.3.0; left out of the ok rates like `unavailable`; `run_completeness`
  and `int_roaster_runs` gain `quarantined`, and `mart_build_profile` gains `run_quarantined`). Every connector
  gets an evening third pass (Shopify: `crawl-retry` on the NAT IP; the others: their own crawl again, on default
  egress). The non-Shopify crawl jobs retry a failed attempt at once (`max_retries = 1`), and the retry stays
  inside the first attempt's window. `crawl-retry` writes `job_manifests` rows and only resumes its own
  connector's parked stores. `crawl --only <roaster>` fetches one roaster even if it is quarantined. Per-job
  memory overrides (`ingest_job_memory`); `crawl-generic` runs with 8Gi.
- The WooCommerce and generic crawls (`crawl-woocommerce`, `crawl-generic`, every pass) leave from a second
  reserved static IP, separate from Shopify's: SiteGround answers Cloud Run's default egress with a 202
  `sg-captcha` challenge. Terraform adds a second subnet, address and Cloud NAT gateway on the existing router, with
  the Shopify NAT's port settings, and outputs `woo_generic_egress_ip`; Shopify's subnet, IP and NAT are unchanged.
  Each job's egress in `ingestion.tf` is now `default`, `shopify` or `woo_generic` instead of a `nat` flag, and
  `Connector.egress` is `dedicated` for WooCommerce and generic. After apply, the runbook (§2.1) has the owner
  check one SiteGround store from the new IP and open a SiteGround allowlist ticket for it.
- **Snowflake share views have upper-case column names (breaking for queries that quote lower-case names).**
  Marketplace consumers now write `RELEASE_RUN_DATE` (or `release_run_date`) without quotes; before, the views kept
  the tables' quoted lower-case names and needed `"release_run_date"`. Snowflake compares quoted names exactly, so
  once the first load after this change recreates the views, a query that quotes a lower-case name fails with
  `invalid identifier`. Before: `select "release_run_date" from SHARE.COFFEE`. After:
  `select release_run_date from SHARE.COFFEE` (or `RELEASE_RUN_DATE`, or `"RELEASE_RUN_DATE"`). The tables in
  `MARKET` keep their names, and the views keep their descriptions in their definition. Columns are compared in any
  case, and the first load after this change recreates the existing views (`copy grants`) without `--migrate`; a
  view it can't recreate (another role owns it, the share is missing it and the loader can't grant it, or its
  grants can't be read) is left as it is, with a warning on the workflow run, and the data still loads. Each
  recreated view is read back, and the job fails if one is no longer in the share. The
  listing's sample queries are unquoted and upper case: query 3 keeps its `EVENT = 'price'` filter, and query 4, a
  summary by origin, is new.

### Fixed

- A shop that opted out could still be asked, when another address redirected onto it. The crawl, the weekly probe,
  the add-roaster forms and the discovery screen now refuse the redirect before anything is asked of that shop (#430).
- Coffees of a store we can no longer read stayed listed and in stock at their old prices. A store with no product read
  for 4 crawled weeks (`unread_delist_weeks`) now lists nothing, with no removal events. public-catalog contract 3.5.0;
  measured in `eval/run_quality`.
- A store the monthly probe moved to the generic crawl because its catalog API didn't answer that once no longer reads
  as empty. When the generic crawl finds nothing, the WooCommerce or Square Online connector that last read the
  store's products is asked in the same visit.
- robots.txt is checked on where an address with `..` leads, encoded or not, as well as on the address as written:
  `/product/../wp-admin/x` no longer passes a `Disallow: /wp-admin/`.
- A WooCommerce store that redirects every query string away answers its first 10 products whatever page is asked for,
  and its other coffees went unread. They are now read one by one from the sitemap, each at its own Store API address,
  with the same ids, text and prices as the listing gives. No data contract changes.
- WooCommerce catalogs are read past products a store counts but doesn't list. Such a store answers a page short, and
  the crawler took that for the store's page size, or for the end, and never read its later coffees. When the
  store's headers count more, a short page no longer ends a listing until every counted position was asked for (or
  1,000 in a row, or 100 pages, show nothing new). A page that fails past that point keeps what was read, as partial.
- The weekly usage check failed every week because the two IP-to-city files `config/geo.lock` pins were never uploaded,
  and its issue blamed the Hub token (#267, #251). A new workflow, `usage-geo.yml`, prepares and uploads them
  (`coffeedata geo-publish`, add only). A build that stops or fails a check now opens `prod:usage-build` with
  the reason, the stale-events alert survives it, and a dataset that can't be listed is one line, not a traceback.
  `config/geo.lock` now pins the uploaded files: DB-IP's December 2026 release and GeoNames of 2026-12-28.
- The MCP server tells the assistant why a call failed: which field of a shot is wrong and what it takes, the grinders
  Setup knows, DuckDB's message for a query, or that the catalog couldn't be read. It used to say only "Error executing
  tool log_shot". An unexpected failure, such as storage, is still reported without its text (#357).
- Roaster states and cities are cleaned before they are served. The site's State filter showed Michigan with 4
  roasters while the release had 52: discovery wrote Overture's ISO 3166-2 form (`US-MI`) and the seed the USPS
  code (`MI`), and the filter knew only the code. stg_registry now writes a US roaster's state as its USPS code
  (macro `usps_state`; discovery writes the code too, `discover.usps_state`), and tidies its city and spells it as
  the Census Gazetteer spells that place in the roaster's state (macro `clean_cities`, seed `us_places`, public
  domain): "Saint Louis" and "St Louis" are St. Louis, WACO is Waco. Three error-severity gates hold it
  (`public_states_are_usps`, `public_cities_are_clean`, `roaster_countries_are_iso`). On the 2026-12-14 release:
  1,766 roasters' and 43,203 coffees' state change, 35 roasters' city (eval/locations/README.md). public-catalog
  contract 3.3.0 (two quality rules added; no column, type or enum changed).
- **One spelling per origin region.** The release of 2026-12-14 showed one region in several spellings within one
  origin country ("Sul de Minas", "Sul De Minas" and "Sul-de-Minas"; "HueHueTenango"; "Tarrazu" and "Tarrazú").
  dim_coffee now shows one spelling per region within an origin country, matched by case, spacing, hyphens and
  accents (macro `origin_region_key`): the spelling with the most accents (Tarrazú, not Tarrazu), then the one most
  of the region's coffees carry, then a place name's capitalisation, then fewer capitals. Never across countries;
  the captured value stays in stg_products and stg_enrichments. An error-severity gate holds it
  (`public_origin_regions_are_distinct`). On that release: 35 regions, 36 spellings and 109 coffees changed
  (eval/origin/README.md). public-catalog contract 3.4.0 (a quality rule added; no column, type or enum changed).
- **unrivaledcoffee.com's seed platform is `shopify?`, not `other`.** An audit of the 71 generic stores that failed on
  2026-11-16 (each store's robots.txt and home page, read once under robots.txt, through the probe's own markers)
  found it now serves Shopify's robots.txt and theme. `shopify?` still maps to the generic connector, so no product's
  output changes; the other 70 seed rows already matched what the probe's markers say.
- **A failed fetch says why it failed.** On 2026-11-16 about 30 stores were stored as only
  `FetchError: RobotsUnavailable <url>`: the catalog call wrapped robots.txt's own message ("robots.txt for X failed
  (ConnectError: ...)") down to its class. `fetches.error` now keeps the wrapped message and starts with the failure's
  kind, `[kind] ` (`http.failure_kind`): dns, connection_refused, connection_reset, tls, connect_timeout,
  read_timeout, local_address, deadline, disallowed, too_large, challenge_<status>, block_<status> or
  http_<status>; no prefix when no kind fits.
  A host remembered as down keeps its kind for the fetches that fail fast on it. `transport_errors` phases gain
  local_address ("Cannot assign requested address": no local address or port, which is not necessarily the NAT).
  Recording only: retries, pacing, robots.txt handling and when to stop are unchanged. Raw contract 1.8.0: the same
  columns as 1.7.0 (interface unchanged); what `fetches.error` holds changed.
- **A crawl ends `deadline` only when its deadline stopped work.** `crawl` and `crawl-retry` said `deadline` for any
  partial catalog, so WooCommerce and generic reported it on every pass while using about a fifth of their window
  with no store skipped: their partials were a count that differs from `X-WP-Total`, or a failed product page or
  sub-sitemap. Now the end status (`connectors.end_status`) is `deadline` for stores never started (`skipped`),
  fetches the deadline cut off mid-catalog (`detail.stopped_deadline`: an `http.DeadlineReached` behind the fetch),
  blocked stores parked at it (`parked_at_deadline`) or not retried past it (`not_retried_at_deadline`), else `done`, with `detail.partial` and `partial_every_week` kept. The admin's Week says "hit its time limit" only
  for those (older partial-only `deadline` rows read as done), and lists partial catalogs as a calm line of their own. Manifest contract 1.3.0 (descriptions only);
  RUNBOOK §5.3.
- The probe stops at a refusal: an edge's challenge on any status (a 202, a 403 with `cf-mitigated`, a 503), or a
  429 or 430 its retries didn't get past, on `/products.json` or the home page is recorded (`blocked`, or
  `http_429`/`http_430`) and nothing more is asked of the site. It used to swallow it, ask the WooCommerce Store API
  on the same host (or the home page at `www.`), and record `ok`. A plain 5xx still falls back as before. A pause
  doesn't count as probed (registry and `int_roaster_state`), so the place is asked again next run instead of
  backing off as unreachable.
- **A release whose coffee-or-not verdicts weren't checked is never served (#181).** The 2026-11-09 weekly build ran an
  image without a verdict model, its gate never ran, and it was served for a week. Now a build with no verdict model,
  the gate off, or no passing `verdicts_cover_catalog` is recorded as failed. `serve`, `rollback` and `site --served`
  refuse such a release unless a named rules-only override allows it, and the build record and serving log carry the
  override. On a remote lake every form of the override is refused, and `weekly.yml` no longer passes one. A plain
  `rollback` skips releases that can't be served. The build job's `classify` waits up to 45 minutes for the week's
  verdicts. Build records gain `verdict_model`, `verdict_definition`, `configured_image`, `rules_only_override` and
  `verdicts_in_flight`.
- **A product reclassified as not coffee is no longer counted as delisted (#181).** `fct_price_event` now keeps only
  coffees in `dim_coffee`, so such a product's events go with it instead of reading as a removal. This changes a
  public figure: the site's weekly "delisted" count for the 2026-11-16 week drops by 358 (3,229 to 2,871), and for
  2026-11-09 by 23 (2,583 to 2,560). Price changes are unchanged, and `public_price_event` was already filtered.
  `fct_price_event`'s relationships test to `dim_coffee` is now an error.

- **No published value comes from OpenStreetMap (#90).** `public_roaster` left out roasters known only from
  OpenStreetMap (ODbL), but `stg_registry` took a roaster's name, city and state from its newest registry row
  whatever the source, so a roaster found by Overture and later by OpenStreetMap would have published
  OpenStreetMap's values. A roaster known from an open source (Overture, the curated seed or a manual add) now takes
  them from open sources only (per field, the newest non-null open value); a value only OpenStreetMap gave stays
  null. A source counts as open only as a whole name (`overture`, `overture-<release>`, `curated`, `manual`), so
  `is_publishable` no longer accepts a name that merely starts like one. New staging tables `stg_registry_records`
  (the lake's registry records, with `is_open_source`) and `stg_roaster_seed` (`config/roasters.csv`), and macros
  `is_open_source` and `is_open_record_source`. Public contract 3.2.0 adds the error rule
  `public_values_have_open_provenance`: every published roaster name, city and state is one an open source gave.
  No published value changes on today's lake, whose registry has no discovery rows yet.

- **The `discover` and `probe` jobs record new roasters, and say that they ran.** Neither had left anything in the
  lake: `discover` runs monthly and its first slot (Nov 1) came before the schedule was on, so the registry stayed
  empty, and the seed's roasters were all probed 2026-10-26, so the probe found nothing stale (until 2026-11-30)
  and exited 0 without a trace. Now each source (OSM, then Overture) is recorded and published on its own, an
  Overpass outage is bounded and fails the execution without losing Overture's rows, the Overture scan runs in half
  the memory, the probe writes its results in batches as it goes, asks never-probed roasters first and stops at a
  deadline, its publish runs whatever its exit, and both jobs write `job_manifests` rows (jobs `discover`, `probe`).
  RUNBOOK §5.7 says how to run discovery by hand.

- **Claude's coffee-or-not verdicts now fail loudly when they can't run.** They never ran in production: the Terraform
  variable `verdict_model` defaulted to empty, `coffeedata classify` printed a skip message and exited 0, and every
  release was classified by the rules alone (on the sealed set, 10.7% of the products they keep are not coffee,
  against 2.7% with verdicts). `classify` (and `weekly`, before it crawls) now exits non-zero without a verdict model
  or Anthropic credentials, and `classify` also when Claude rejects its batch submit; `--allow-rules-only` or
  `COFFEEDATA_ALLOW_RULES_ONLY=1` is the explicit opt-out for local and dev runs (`make` sets it for a local lake, and
  the tests set it). The build job's chain fails its execution on a failed classify. `dim_coffee` gains
  `classified_by` (`claude` or `rules`) and `verdict_model`, and a new gate, `verdicts_cover_catalog`, fails a build
  with no verdict model or with under 85% of listed coffees decided by a verdict (public contract 2.5.0: the rule and
  its threshold, no column change; #108). `verdict_model` is required in Terraform. RUNBOOK §5.5 covers the gate and
  the backfill.
- Catalog: parts, cups and test listings dropped; Java and multi-origin titles fixed (#27). Typed coffee names
  crowded out by shared words now match (#57).
- Site: copy fixes (#26). The site workflow renders the served release (#59) and skips while nothing is served
  (#65). Without a Hugging Face export the launch page leaves out its "Query it from anywhere" section (the
  example query and the how-it's-built steps beside it) rather than show a placeholder path (#89).
- Issue forms: the add-roaster form reads a state as a code or a full name (#28).
- Lake: a table with no folder on Hugging Face reads as empty (#31), and a remote table is read only once the
  dataset has its folder (#47).
- App: lot ranking, roast-date checks and one read per photo (#44); per-photo upload locks pruned and one UTC rule
  for future roast dates (#50); Save reads "Saving…" until the server replies (#58); fresh pages after writes, no
  duplicate resends and roast-date checks (#66).
- Tests: a date-dependent bag comparison test (#51).
- Builds: every "latest" pick has a total order, so the same lake builds the same tables whatever order DuckDB
  reads rows in. Ties in time are broken by the batch id (the counted batch of a roaster-week, a roaster's last ok
  fetch), by the value picked (probes, registry names, an attempt's adapter, a partial run's reason and a challenged
  run's edge, verdict labels: `coffee` first, so a tie with `coffee` never removes a product, then the label) or by the row's hash
  (enrichments), and the registry's lake sources are listed alphabetically (`string_agg` without an order gave
  different orders on different reads). `mart_dial_in` and `mart_bag` take every `best_*` value from one shot:
  the highest rated, the latest of equal ratings, then `shot_id` (before, equally rated shots gave arbitrary and
  possibly mixed values). `registry.STATE_SQL` breaks ties as `dim_roaster` does. On the real lake (2026-11-04
  copy) no pick had a tie and no roaster had two lake sources, so no catalog output changes; one of four
  coffee-and-grinder groups in the shot log had equally top-rated shots with different recipes.
- Crawl memory (#91): `crawl-generic` was OOM-killed at 2Gi on 2026-11-02. Every httpx response refers to itself
  through its stream, so each page body waited for Python's full garbage collection; the client now breaks that
  cycle once the body is read. A response body is capped at 32 MiB (`COFFEEDATA_MAX_RESPONSE_MB`; a sitemap
  64 MiB, above the protocol's 50 MB): a larger one fails that roaster's fetch instead of the job. Sitemaps are
  matched lazily on their bytes, up to the URL limit.
  An exception from one roaster's fetch is always that roaster's error.

### Security

- The Google Play upload key is made and kept in Secret Manager, never on a laptop, in chat, in a GitHub secret or
  in Terraform's state. The main root adds the empty secret `play-upload-keystore`, which holds one JSON version
  `{keystore_b64, alias, password}`, and two accounts with grants on that secret only (`src/terraform/play.tf`):
  `registry-coffee-play-keygen` (secretVersionAdder and viewer) and `registry-coffee-play-sign` (secretAccessor).
  Genesis gives each its own workload identity pool (`src/terraform/genesis/play.tf`), not the deploy account's.
  keygen accepts only `play-upload-key.yml` on main, dispatched. sign accepts only `android.yml`'s sign job on main,
  dispatched, in the `play-upload` environment. The new Play upload key workflow generates the key once (PKCS12,
  RSA 4096, alias `upload`), refuses when a version exists and prints only the upload certificate's fingerprint.
  android.yml's sign job reads the key from the secret and no longer reads PLAY_UPLOAD_KEYSTORE_BASE64,
  PLAY_UPLOAD_ALIAS, PLAY_STORE_PASSWORD or PLAY_KEY_PASSWORD (android/README.md, "GitHub releases").
- Crawler (the 2026-11-21 review, F1, F2, F7, F8; `coffeedata/netguard.py`): it connects only to globally routable
  addresses, every redirect hop checked and each connection made to the address it vetted, and never to an IP
  literal (the registry refuses them too). A robots.txt that redirects off the host's own site is robots.txt
  unavailable: nothing is fetched, and no stored copy stands in. Only sitemap and product URLs on the store's own
  site are read (a redirect from one is still followed, address-checked and under that host's robots.txt); a sitemap
  with none is a failed fetch, never an empty catalog, and caps far above any catalog make the fetch partial when
  reached. A WooCommerce variation id that isn't digits is dropped like a gone size. Each request has a total time
  limit of 120 s, not retried, and never read as the host being down.

- From the 2026-11-18 self-assessment: the weekly and issue-form workflows set each secret only on the step whose
  `coffeedata` command reads it, and a test keeps workflow- and job-level `env` free of secrets; a bag's `photo_id`
  is checked like the other ids; the app's in-memory label reads, replies and daily read counts are capped, least
  recently used out first; password checks past a short waiting line are turned away with a 503 and Retry-After
  instead of tying up request threads (the hashing parameters are unchanged); and registry.coffee publishes
  `/.well-known/security.txt` (RFC 9116), pointing to SECURITY.md's private reporting route.

- Model input (the 2026-11-21 review, F3): Claude's enrichment answer is held to its schema's keys and to size limits
  above every value enriched so far, and an answer that isn't a JSON object is skipped instead of stopping the
  batch. The MCP server's `search_coffees` returns roasters' text marked as data, its read tools are annotated
  read-only, and `log_shot` writes only after the person confirms (or with `COFFEEDATA_MCP_WRITES=1`).

- App: the sign-in, join, reset and change-password forms post, so a form app.js didn't wire never puts the
  password in the URL, and the sign-in screen's clearing of offline pages can no longer stop the forms being wired.

- App (the 2026-11-21 review, F5, F6, F10, F11): Sign out ends the account's sessions on every device (a copied
  cookie no longer works afterwards), so Setup has one Sign out, which says so. Choosing a bag is a same-origin POST;
  a GET of the old address changes nothing. The service worker clears the kept pages itself whenever it sees the
  session is over (a 401, the sign-in screen, a photo sent to sign-in). The app's DuckDB reads pass file paths as
  parameters, and `photos.load` checks the photo id itself.

- App: queued writes are bound to the account that queued them. After an account switch, a queued save is held on
  the phone instead of being written under the other account (#56).
