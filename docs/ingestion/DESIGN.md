# Ingestion: design (Shopify first)

Status: POC (draft PR). The Cloud Run jobs, the NAT and its egress IP (34.172.156.113) are applied in production
with the schedule off (RUNBOOK.md §2); the second NAT IP, for WooCommerce and generic (section 9.1), is applied
with RUNBOOK.md §2.1; nothing crawls on a schedule from Cloud Run yet. The confirmation run on Cloud
Run decides whether the cutover ships.

**Terms used below.**
- **A, B, C**: the three designs compared. **A** = one omnibus job for every connector. **B** = one job per connector,
  then a weekly merge. **C** = Shopify split into 7 daily shards, plus retry sweeps.
- **S1, S2**: the two simulation scenarios. S1 = per-store limits only. S2 = S1 plus an IP-wide limit of 2 req/s.
- **v1, v2**: the Shopify pagination fixes. v1 = resumable pagination (a 429 mid-catalog continues from that page);
  v2 = v1 plus the conditional short-page stop (section 6).
- **Pooled egress**: an outbound IP shared with other tenants (this research environment's egress, Cloud Run's
  default egress, GitHub-hosted runners), as opposed to one dedicated NAT IP only we use.
- **The owner**: the repository's maintainer, who runs the runbook. **#62, #67**: earlier and companion PRs
  (#62 per-store backoff and deferred rounds; #67 the secondary crawler). "Research §n" is a section of
  [`evidence/research/shopify-503.md`](https://github.com/jtouley/coffee-data-tracker/blob/archive/shopify-arch-evidence/evidence/research/shopify-503.md)
  on the evidence branch.

## 1. Decision

**Design B wins: one job per connector, a weekly merge, then enrichment, then the build and gate, then publish.**
Egress is a per-connector setting (Shopify: one dedicated NAT IP; WooCommerce and generic: a second one, section
9.1; Squarespace and Square Online: Cloud Run's default egress). Pacing
is per-connector config too: a request budget, a shuffled store order and a crawl window.

The owner's rule is that the simplest design that meets the bar wins. The bar: the big stores complete, every job
inside its time limit, the quality gate passing, and room to extend without overbuilding.

- **C is deferred, not rejected** ("Deferred: daily shards (C)" below). On shared egress the IP is the lever, not
  the schedule. Its pacing idea stays, as per-connector config in B: max requests/s, a shuffled store order and a
  crawl window. C becomes a candidate again once Shopify is on a dedicated IP.
- **Between A and B, B wins**, because only B meets the bar on Cloud Run:
  1. **Per-connector egress needs per-connector jobs.** On Cloud Run, egress (default, or Direct VPC through Cloud
     NAT) is set per job. A runs every connector in one job, so Shopify can't get a dedicated IP while the others
     stay on default egress unless A is split into per-connector jobs, which makes it B.
  2. **Big stores complete across jobs.** Parked progress (the pages of a store blocked mid-catalog) has to outlive
     the job that parked it. B already has a persistent raw zone outside HF (GCS on Cloud Run), and parked progress
     lives there. A keeps it in the lake's local staging, which is lost between Cloud Run jobs unless A adds the same
     zone.
  3. **Contracts and the control plane.** B has the manifest/control contract the owner asked for: `job_manifests`
     records the job, connector, status, counts, egress IPs, per-IP refusals and code version. Its three internal
     contracts are versioned and tested. A has neither.
  4. **The real data doesn't separate them** (section 2): A had 97.4% [96.2, 98.2] ok and B had
     96.3% [94.9, 97.2]. The intervals overlap, and A's run had two advantages that come from conditions and shared
     code, not from its design.
- **What B costs over A:** one Cloud Run job per connector instead of one omnibus job, more Scheduler entries
  (section 7), and a merge step. Anything more waits for a metric that calls for it (the "Next" list, section 13).

## 2. Comparison

The evidence is archived on pushed branches, not copied into this repo's docs:
- [`archive/shopify-arch-evidence`](https://github.com/jtouley/coffee-data-tracker/tree/archive/shopify-arch-evidence/evidence)
  holds each design's notes, sim and real-crawl results, the response logs (no page bodies), the analysis scripts,
  and the research. Start at its `evidence/README.md`.
- [`archive/shopify-arch-a`](https://github.com/jtouley/coffee-data-tracker/tree/archive/shopify-arch-a),
  [`-b`](https://github.com/jtouley/coffee-data-tracker/tree/archive/shopify-arch-b) and
  [`-c`](https://github.com/jtouley/coffee-data-tracker/tree/archive/shopify-arch-c) hold each design's code as it
  ran.

### Real crawls: all 1,070 ingestable Shopify roasters (1,045 hosts), 2026-10-31, this environment's pooled egress

| | A (run 2, final) | B | C (7 shards + sweep) |
|---|---|---|---|
| When (UTC) | 18:26–19:01 | 19:21–20:05 | shards 20:25–23:25, sweep 23:25–01:34 |
| Lake history (last known product counts) | **yes**: seeded with A's run 1 | none | none |
| Shopify rate | 3 req/s, 32 workers | 3 req/s, 32 workers | 1.5 req/s per shard |
| Code | #62 + v1 + v2 (18:06) + A's burst fix | #62 + v1 + v2, frozen before ELT | #62 + v2 (18:24), old burst rule |
| Wall | 34.8 min (job 27.1 + crawl-retry 7.7) | 44.1 min (job 26.0 + crawl-retry 18.1) | 7 × 11.5–13.0 min (86.5 min of jobs over 3 h) + sweep 128.3 min |
| Requests sent | 3,005 | 4,101 | 4,135 (shards 3,673 + sweep 462) |
| 429 / 430 / 503 | 670 / 0 / – | 816 / 0 / 17 | 779 (shards 504 + sweep 275) / 0 / 6 |
| First catalog request answered 429 | 205 of 1,044 = 19.6% [17.3, 22.2] | 230 of 1,044 = 22.0% [19.6, 24.6] | shards 0–4: 146 of 753 = 19.4%; shards 5–6: 14 of 312 = 4.5% |
| **ok** | **1,042 = 97.4% [96.2, 98.2]** | **1,030 = 96.3% [94.9, 97.2]** | **1,027 = 96.0% [94.6, 97.0]** |
| Refused (page 1 never served) | 14 | 20 | 27 (routed to the HTML stub) |
| Parked mid-catalog (pages kept) | 12 | 18 | 13 |
| Other failures | 2 (javamasters 404, biggunscoffee robots) | 2 | 3 |
| Platform-wide pauses | 0 | 0 in the job, 7 in crawl-retry | 1 per shard in 0–2 and 4, several in the sweep |
| Every job inside 240 min | yes | yes | yes |
| A's 11 page-2 failures from run 1, now ok | 7 | 4 (3 more expected with history) | 6 |

All three runs were per-store in pattern: every Retry-After was 60, robots.txt never got a 429, and there were no
430s. The pooled egress IP wasn't logged in any run, which is why this PR adds IP logging.

C's final numbers include its retry sweep (section 2.1).

**Where the differences come from (not the design):**
- **History.** v2's short-page stop ends a catalog at a short page only once the store's last known product count is
  reached. A's run 2 had that history; B and C didn't, so every store also asked for its empty last page. That
  means more requests and more 429s, and some stores parked on the empty page (B: Counter Culture, Colectivo and
  Coffee AM were served page 1 and parked on page 2). This favours A, and is shared code.
- **Burst rule.** A's run carried a fix that B and C don't have: only a store's first block in a run counts towards
  platform-wide detection. C's logs show the old rule tripping a 60 s pause of all Shopify and a cut to 0.38–0.75
  req/s in most shards and in the sweep. B tripped 7 pauses in crawl-retry. This is shared code (ratelimit.py), and
  this PR now carries A's fix (section 6).
- **Time of day and earlier traffic.** The runs were 1–8 h apart, against the same stores from the same egress, so
  per-store windows from the earlier runs may still have been open. C's shards 5–6 (22:29 and 23:13) saw 4.5%
  first-contact 429s against 19.4% in shards 0–4. Shards 0–4 ran at half A's and B's rate and still matched their
  ~20%. The drop in 5–6 came with a later hour and with 32-minute gaps instead of 2–16, so the cause can't be
  pinned down from one night.
- **Egress IP.** It was the same pooled egress, but the IP(s) weren't recorded, so equal IPs can't be shown.

### Simulation (localhost mocks, the same scenario for all, 2,545 stores, clock ×10)

| | A | B | C |
|---|---|---|---|
| End-of-week ok, S1 (Shopify) | 96.4% (93.3%) | 96.4% (93.2%) | 96.5% (93.4%) |
| End-of-week ok, S2: an IP-wide limit of 2 req/s | 96.4% with history; **86.4% on a first run (gate fails)** | 93.7% (Shopify 86.7%: v2's backed-off stores never trip the platform pause, and 433 were parked) | 96.5% (1.5 req/s stays under the limit) |
| Longest job | 48.5 min | 24 min (S1), 44 min (S2) | 12.9 min |
| Inside 240 min | yes | yes | yes |
| Refused | 65 | 66 | 65 |
| Woo outage / kill at 50% | recovered by Tuesday's resume; the rerun redid ~400 finished roasters | 0% in the outage slot, 97.4% in its resume slot; the kill kept 200 of 349 | the sweep recovered 227 of 233; the re-run skipped 48 checkpointed |
| dbt marts unchanged under ELT | 34 models row for row | 17 tables identical | 26 tables row for row |
| Scheduler entries / jobs | ~4 / 3 | 13 / 4 definitions | 11 / 7 |
| New connector (bigcartel) | ~6 files, limiter wired into ingest.run | 4 files: adapter + 2-line registration + one `Connector(...)` line | adapter + TOML block + 4 lines |
| Manifest/control contract | no | yes (`job_manifests`, versioned) | yes (`control/v1`) |

In S2, B's result and A's first-run failure are both the shared v2 pagination code under an IP-wide limit: stores in
page backoff stay quiet. C avoids it only by its lower rate. On a dedicated IP, an IP-wide limit is driven by our
own rate, so it is set by B's per-connector `rps` (section 8).

### 2.1 C sweep: final numbers

The sweep ran 23:25–01:34 UTC (128.3 min, inside its limit) over the 57 stores the shards had parked or refused.
It ran in 4 waves (+0, 15, 60 and 120 min, each after the stores' Retry-After):

| wave | due | ok | routed as refused | requests | rate-limited |
|---|---|---|---|---|---|
| 0 | 49 | 14 | 16 | 283 | 148 |
| 1 | 8 | 0 | 0 | 45 | 32 |
| 2 | 18 | 2 | 5 | 90 | 67 |
| 3 | 8 | 0 | 6 | 44 | 28 |

- **Recovered:** 16 of 57 (28%). 13 are still parked, 27 were routed to the HTML stub as refused (2 jobs ≥ 1 h
  apart), and 1 failed with another error: 16 + 13 + 27 + 1 = 57.
- **The rate didn't help.** The sweep sent 462 requests and got 275 429s (60%), 0 430s and 6 503s. Its first
  contacts were refused on 45 of 57 stores (79%), at 0.39–0.75 req/s after its platform-wide pauses.
- **C's final result for all 1,070 stores: 1,027 ok = 96.0% [94.6, 97.0]**, with 27 refused, 13 parked and 3 other
  errors. Of A's 11 page-2 stores (from A's run 1), 6 are ok. Of the 22 stores A's run 1 refused (the table shows A's
  run 2, with 14), 3 are ok, 6 parked and 13 refused. C's 27 refused overlap 13 of those 22 and 9 of B's 20.

## Deferred: daily shards (C)

Design C splits Shopify into 7 daily shards (sha256(id) mod 7, one per weekday), each at 1.5 req/s, with retry-sweep
jobs and an HTML hook: 11 Scheduler entries. **It is deferred, not rejected: it's premature.** On shared egress, the
evidence says the IP is the lever now, not the schedule. One signal says pacing might still matter.
- **First-contact 429s ran at about 20% in all three designs on shared egress**: A 19.6%, B 22.0%, and C's shards
  0–4 19.4%, even at C's half rate. C's shards 5–6 dropped to 4.5%, but they ran once, later, and after longer gaps,
  so they don't show that spreading works (section 2).
- **Retrying on shared egress yields little.** C's sweep covered 57 candidates in 4 waves over 128 min:
  - 16 recovered (ok), 27 were routed as refused, and 13 are still parked;
  - 275 of its 462 requests (60%) were rate-limited;
  - its first contacts were refused on 45 of 57 stores (79%) at 0.39–0.75 req/s (section 2.1).

  Those stores had already refused, so the 79% isn't comparable to the population's 20%. It shows that a low rate
  didn't clear their refusals.
- **Shopify staff tie challenges to shared-IP reputation, not to request rate** (research §1, thread 39056: "the
  bot's request rate did not cause the challenge"; dedicated egress is "the safest workaround").

**Why it is deferred, not rejected.** The first-contact 429 rate fell from 16–27% on shards 0–4 to ~4.5% on shards
5–6 (7 of 159 and 7 of 153), after 32-minute gaps. It is confounded with the time since A's and B's crawls ended
(shards 5–6 started 2.5–3 h after B), so it could be per-store windows closing rather than C's spacing. But it's
the one signal that pacing might matter. The confirmation run's arm 3 tests only part of it: a **low rate** on the
dedicated IP, not stores spread over hours (section 10).

Once Shopify is on a dedicated IP, our own rate decides that IP's reputation, and C
becomes a candidate again. Until then its pacing lives as per-connector config in B (rps, a shuffled order, a
crawl window, section 8).

**The trigger to revisit C:** in the confirmation run (section 10), the low rate on the dedicated IP gets a higher ok
share than full rate, with Wilson intervals that don't overlap, **and** B can't fit that pacing for a whole week's
Shopify crawl inside one job's 240-min limit. If the low rate fits in one job, it stays a config change in B. Testing
C's spacing itself (stores spread over hours) needs a main-pass spread in B first (Next).

C's code and results are on the archive branches: its code on
[`archive/shopify-arch-c`](https://github.com/jtouley/coffee-data-tracker/tree/archive/shopify-arch-c), and its real
crawl (logs, jobs, control manifests) and sim under `evidence/arch-compare/C` on
[`archive/shopify-arch-evidence`](https://github.com/jtouley/coffee-data-tracker/tree/archive/shopify-arch-evidence/evidence).
C never had a PR.

## 3. Services (one job, one responsibility)

| Service | Command | Reads | Writes |
|---|---|---|---|
| Discovery, probing | `coffeedata discover osm overture`, `coffeedata probe` | open datasets, stale roasters' sites | `registry`, `probes` |
| Connector ingest | `coffeedata crawl --connector X` | registry, lake history, its partition | `raw/connector=X/run_date=W/` (snapshots, bodies, fetches, run_manifests), parked progress, `job_manifests` |
| Parked-store retry | `coffeedata crawl-retry --connector X` | its parked progress | the same partition |
| Weekly merge | `coffeedata merge` | `job_manifests` (who landed), the partitions | the lake's `run_manifests/ fetches/ snapshots/ bodies/run_date=W/`: today's raw-run shape |
| Post-load enrichment | `coffeedata enrich-week [--submit]` | `job_manifests` (merge done), raw rows | `enrichments`, `llm_batches` |
| Verdicts | `coffeedata classify` (fails without a verdict model or key, unless rules only is allowed) | snapshots, bodies, `verdicts`, `verdict_batches` | `verdicts`, `verdict_batches` |
| Build + gate, publish | `coffeedata build`, `coffeedata publish` | the lake | marts, release, `builds` |
| Fetch-health check | `coffeedata fetch-health` (polled; section 14) | `job_manifests`, the lake, a copy of the week's partitions (fetches, run_manifests) | `job_manifests` (job `fetch-health`: the verdict and its list); exit code (systemic: emails the owner) |
| Egress check | `coffeedata egress-check` | `job_manifests` (production crawls; arms are left out) | exit code (a failed build emails the owner) |
| Secondary crawler (deferred) | `coffeedata pages` (#67, not in this branch) | refused stores | the same raw shape |

The shared code is the HTTP client (`http.py`), lake I/O and `SCHEMAS` (`lake.py`), the adapter interface,
`ingest.run`, the control plane (`control.py`) and the coffee decision (`products.py`, used by dbt, enrichment and
the registry). There is no per-service copy.

**New connector** = `adapters/<name>.py` + an `ADAPTERS` entry + the platform mapping in `models.py` + one
`Connector(...)` line (its schedule, rps, egress, crawl window). Merge, enrichment and build don't change.

## 4. ELT

- **Ingest only extracts and loads**: snapshots, bodies, fetches and manifests. It extracts no attributes and
  classifies nothing at crawl time. `fetches.coffees` and `snapshots.is_coffee` stay null in new rows; the columns
  remain for the raw shape.
- **Enrichment is a separate job after the load.** It reads raw from the lake and picks Claude's candidates with the
  build's own rules (`products.py`, shared with `int_products`). It runs after the merge and before the build.
- **Verdicts are required, and their absence is loud.** Every product the rules don't exclude outright is decided
  by Claude's stored verdict where there is one (`int_products`, `products.decide`), and `dim_coffee` carries what
  decided it (`classified_by`: `claude` or `rules`, and `verdict_model`). Until 2026-11 the build job had no verdict
  model, `classify` skipped with exit 0, and every release was the rules alone. Now `classify` exits non-zero
  without a model or key, the build's `verdicts_cover_catalog` test fails without a model or when under 85% of
  listed coffees are `claude` (expected about 95%: this week's new versions wait a week, and `unsure` falls back to
  the rules; the evidence is in `dbt/dbt_project.yml`), and Terraform requires `verdict_model`. Local and dev runs
  opt out explicitly (`--allow-rules-only`, `COFFEEDATA_ALLOW_RULES_ONLY=1`). RUNBOOK §5.5.
- **Enrichment submits to Claude only with an explicit `--submit`**, and only with credentials. Without it, it
  counts candidates and sends nothing. Sims and tests never pass it. (One sim sent two real batches before this guard
  existed; the owner let them run.)
- **Roaster status is unchanged from `main`.** `main` reads the coffee count each crawl recorded
  (`fetches.coffees`), which an ELT crawl no longer fills. dbt now recreates that count for such a fetch in
  intermediate models, with the crawl's own rule (`classify.is_coffee`, the rules alone: no verdicts, not the
  listed count, no suspect-run filter): `int_uncounted_records` → `int_uncounted_products` →
  `int_fetch_product_inputs` → `int_crawl_rule_coffees` → `int_fetch_coffees` → `int_fetches`
  (`coalesce(recorded, counted)`). `dim_roaster.sql` is `main`'s, except that it reads `int_fetches` instead of
  `stg_fetches`; the crawl's own count (`registry.count_last_ok`) does the same. Moving status out of the dim is a follow-up (section 13).
- **Checked on a local, read-only copy of the lake** (runs 10-26 to 10-30), with `coffeedata build` on `main` and on
  this branch, for run dates 10-26 and 10-30:
  - every table both builds share is identical row for row, on every column they share (build ids aside);
  - the branch only adds columns (`stg_fetches.partial`, `int_runs.partial`/`is_current`/`prev_complete_run`/
    `next_complete_run`, `int_run_walk.partial`,
    `int_run_quality.partial`, `int_roaster_runs.unavailable`, `run_completeness.unavailable`) and the three
    intermediate models above, which are empty on this lake (every fetch in it recorded its count);
  - the gate outcome is the same on both: 10-26 passes; 10-30 fails the same completeness and ok-rate checks,
    because that run is partial in the lake.
  - Roaster status is `main`'s, including kaldi.com and hikersbrewcoffee.com (hiker.coffee): both `active`.
    kaldi.com's 10-26 fetch hit the old 20-page cap (5,000 products, all equipment parts such as BUNN kits; its
    coffees come later in the catalog). The crawl's rules then counted 3,459 of them as coffee; today's rules count 0,
    so it lists 0 coffees while its status, from the recorded count, is `active`. The live store sells coffee
    (24 products in /collections/latin-american-gourmet-coffee). steamshovelcoffee.com and sumerce.coffee stay
    `no_coffee` as on `main`, though their live stores sell coffee and the build lists 1 and 4: the status
    follow-up fixes both kinds of mismatch.

## 5. Contracts (versioned and tested)

The internal contracts are ODCS v3.2.0 YAML in `contracts/internal/<name>.odcs.yaml` (tagged internal, never
published), written by hand. [covenant](https://github.com/jtouley/covenant) holds them: `covenant check` validates
each and compares its columns and types with `lake.SCHEMAS`, which the jobs write with; `covenant generate` writes
dbt's base models and their tests from them; and `covenant lint versions` refuses a change without the new version it
needs. `tests/test_raw_contracts.py` checks that each producer writes exactly its contract's columns, and that a coded
column's values are the code's.

| Contract | Version | Tables / files | Producer → consumers |
|---|---|---|---|
| **raw** | **1.2.0** (this PR adds `fetches.blocks` in 1.1.0, then `fetches.partial` and the `unavailable` status in 1.2.0) | `snapshots` (run_date, batch_id, fetched_at, roaster_id, product_id, handle, url, title, platform, vendor, product_type, tags, image, body_hash, variants, is_coffee, published_at, payload_hash); `bodies` (body_hash, body_text, first_seen_run); `fetches` (run_date, batch_id, fetched_at, roaster_id, adapter, status, error, products, coffees, pages, requests, http_statuses, retries, rate_limited, duration_s, code_version, **blocks**, **partial**); `fetches.status` ∈ ok, error, unavailable; `parked/run_date=<d>/<roaster_id>.json` (page, items) | connector jobs via the merge → dbt (int_snapshots, int_product_inputs, stg_fetches), enrichment, registry |
| **manifest / control** | 1.3.0 (1.2.0: the `fetch-health` job and its detail; 1.3.0: what `deadline` means changed: a crawl ends `deadline` only when the deadline stopped work (`skipped`, and detail's `stopped_deadline`, `parked_at_deadline`, `not_retried_at_deadline`), no longer for any partial catalog, which is in `detail.partial`; a reader that filters on `deadline` sees fewer rows from 1.3.0 on; descriptions only, the interface is 1.1.0's) | `run_manifests` (run_date, manifest_id, started_at, roaster_id, status, platform, adapter, mode, code_version); `job_manifests` (run_date, job, connector, shard, attempt_id, started_at, ended_at, status, todo, ok, errors, parked, skipped, requests, http_429, http_430, egress_ips, refusals[ip, stores, refused], code_version, detail) | every job → dbt run_completeness, merge, enrichment, egress-check, fetch-health (and, only with re-fetch on, the crawl passes after it) |
| **enrichment** | 1.1.0 (descriptions and quality rules) | `enrichments` (extracted_at, roaster_id, product_id, body_hash, method, needs_llm, origin_country, origin_region, producer, process, varietals, elevation_masl_min/max, roast_level, tasting_notes, is_blend, is_decaf) | enrich-week → dbt stg_enrichments, dim_coffee |
| **public** | 3.2.0 (2.2.0: `is_listed` keeps a partial catalog's unread coffees listed; 2.2.1 adds AI context; 2.2.2 adds licence, servers, team, tags and units; 2.2.1 and 2.2.2 are documentation only; 2.3.0 adds the release rules on the public tables, #82; 2.4.0: USD prices and US roasters only, raw 1.6.0's `variants.currency`; 2.5.0 adds the `verdicts_cover_catalog` rule and `min_verdict_share`, no column change; 2.6.0 adds `public_roasters_unique_by_host`, one store one public roaster, no column change; 3.0.0: `origin_country` is the ISO 3166-1 short name and `origin_country_code` is added to `public_coffee` and `public_market_weekly`, with the rules `origin_countries_are_mapped` (warning) and `origin_country_iso_matches_iso`; 3.1.0 adds `public_tables_have_no_chain`, chains leave the public tables, no column change; 3.2.0 adds `public_values_have_open_provenance`, no published registry value comes from OpenStreetMap alone, #90, no column change) | `contracts/public-catalog.odcs.yaml` (ODCS/ODPS) | build → the dataset; `tests/test_contracts.py` |

`fetches.blocks` and `fetches.partial` are new and nullable, so older files read back as null; the merge reads a
checkpoint from an older image the same way. Each internal contract now carries a description of every table and
column and its quality rules, each naming what enforces it (`covenant check` fails on an undescribed column, and on
a rule whose test isn't there). They were JSON until they moved to ODCS YAML; nothing read the JSON at runtime, so it was replaced.

**Control plane.** `job_manifests` is the source of truth for what ran, what landed and what's parked. Each job writes
a row when it starts (`running`) and one when it ends (`done`, `deadline`, `failed`). An attempt with only the first
row died. Services read it instead of calling each other: the merge sees which connectors landed, enrichment sees
that the merge ran, and egress-check sees per-IP refusals.

## 6. Shopify crawling (the shared crawler fixes, PAGINATION v2)

Every design got the same fixes, and they are in this PR:
- `limit=250`, `MAX_PAGES` 60 (kaldi.com needs more than 20 pages);
- **resumable pagination**: a 429 mid-catalog waits Retry-After and continues from that page. The page backoffs are
  60/120/240 s and hold no worker. After 3 backoffs the store is parked with its pages kept, including their
  descriptions, and `crawl-retry` resumes it from the blocked page. The 11 big stores (Counter Culture, Death Wish,
  Colectivo, Groundwork, …) failed only because every retry restarted at page 1;
- **the conditional short-page stop**: a short page ends the catalog only once the store's last known product count
  is reached (onyxcoffeelab.com: all 991 products);
- per-store backoff and deferred rounds (#62). A store refused on every try is labelled `refused`.
- **A's burst rule**: only a store's first block in a run counts towards a platform-wide pause, and a 430 still
  pauses the platform (section 13).
- **No store is given up on after one block (PR #98, owner's decision).** On every connector, a 429, 430 or 503, on
  robots.txt, a sitemap, a catalog page, a product page or a WooCommerce variation lookup, is a pause, never a
  failure for the week. So is a 500, 502 or 504 whose Retry-After is over 30 s (`http.server_pause`):
  - the client tries each URL 3 times, waiting each response's Retry-After (else 1 s, then 2 s). A Retry-After over
    30 s (`http.MAX_RETRY_WAIT`) is never cut short: the client stops, and the store is deferred;
  - a deferred store gets the run's 2 deferred rounds (3 attempts in all), each no sooner than its Retry-After or
    a 60 s, then 120 s, backoff (`ingest.DEFERRED_BACKOFFS`), and never later than 5 minutes (below). Only then does
    it end failed, for the next pass;
  - Shopify's catalog pages keep the page backoffs above, then parking. A 430 is backed off like a 429; only a 401
    or 403, or an edge's challenge, is a refusal (`StoreBlocked`, or the challenge itself). A challenge on a later
    page keeps the pages already read as a partial fetch, with no page to resume from (PR #275);
  - Shopify and Squarespace have shared limiters (`Connector.rps`), set up alike: burst counting, the run's earlier
    blocks, and page-backoff stores kept out of bursts. A store's own pause lasts its Retry-After, up to 5 minutes.
    In the deferred rounds a worker waits out pauses up to `max_cooldown` (120 s); a longer one defers the store
    again. The shared limiter applies through `connectors.crawl` only: `cmd_ingest` (the weekly fallback) and
    `crawl-retry` pass no `platform_rps`, so Squarespace has no shared budget there (as on `main`);
  - Shopify's limiter runs at 1.5 requests/s (`SHOPIFY_RPS`, 3 before PR #275), and an edge's challenge from any
    Shopify store stops every Shopify request for `CHALLENGE_PAUSE` (840 s) and halves the pace for the rest of the
    run (run 2026-12-07: Cloudflare challenged our IP for ~10 minutes while the limiter kept starting ~10 stores a
    minute, 114 refused). It applies in every Shopify pass: the crawl, its resume slot and crawl-retry. A pause that
    would end past the run's deadline isn't waited out (`DeadlineReached`), and it restarts the give-up clock at its
    end. Shopify only (`Connector.challenge_pause`): Squarespace's limiter and the screen's treat a challenge as
    before. The 1.5 is a precaution, not a measured threshold: Shopify staff tie challenges to shared-IP
    reputation, not request rate ("Deferred: daily shards (C)" above);
  - a robots.txt block is remembered for its Retry-After (else 60 s, at most 5 minutes), not for
    `ROBOTS_RETRY_AFTER`. A robots.txt answering 204, or any 2xx that isn't a challenge, is the file (RFC 9309
    2.3.1.1: a 204 has no rules, so everything is allowed); a challenge stays "unavailable";
  - a Squarespace sitemap that still answers 429 or 503 on the store's last deferred round falls back to the common
    shop paths, so its catalog isn't lost every week; no products there is an error, never an empty catalog;
  - the hard limits stay: robots.txt rules, Retry-After, and an edge's challenge (below) is never retried or
    deferred.
- **The 5-minute rule (owner's decision on PR #98's final review): we never wait more than 5 minutes for anything a
  store asks for.** In the owner's words: "they can contact us for why, but we'll wait 5 minutes." A Retry-After on
  the catalog or on robots.txt (in seconds or as an HTTP date), the limiter's pause for one store
  (`HostRateLimited`), a 5xx's long Retry-After and a Shopify page backoff are all cut to 300 s
  (`http.MAX_STORE_WAIT`, applied by `http.store_wait`). A store asking for longer is waited for 300 s and asked
  again in the next deferred round: never failed just for asking, and never asked sooner than 300 s. Before this, one
  store answering `Retry-After: 7200` held a run without a deadline for 4 hours of deferred rounds. Two guards keep a
  job inside its window as well:
  - a deferred retry or a page backoff is never scheduled past the run's deadline: the store keeps its error row
    for the next pass (`deferred.past_deadline`), and a Shopify store with pages is parked at once for crawl-retry;
  - every pass has a deadline that fits its 240-minute timeout: the crawls and `crawl-retry` stop starting stores
    at 225 minutes (`Connector.deadline_min`; `cli.CRAWL_RETRY_MIN` without `--connector`), and the weekly
    fallback's two ingest passes at 150 minutes from the run's start (`cli.WEEKLY_CRAWL_MIN`), which leaves
    enrichment, classify's 45-minute wait, the build and the export inside weekly.yml's 240 minutes.

## 7. Cloud Run Jobs + Cloud Scheduler (no Prefect)

**All crawling moves off GitHub Actions to Cloud Run, not just Shopify.** Every request to a roaster, from
discovery, probing, every connector's crawl and crawl-retry, runs as a Cloud Run Job on Cloud Scheduler. So do the
merge, enrichment and the build + gate + publish. Shopify's jobs use Shopify's dedicated NAT IP, the WooCommerce and
generic crawls a second one (section 9.1); the rest use default egress. The Terraform is `src/terraform/ingestion.tf`, and the owner's steps are in `docs/ingestion/RUNBOOK.md`.

Why:
- **One runtime** for the weekly pipeline, with one scheduler, one secrets store (Secret Manager, the app's own
  secrets by name) and one log path (Cloud Logging). `alerts.tf` emails the owner on any failed job execution and on
  a Scheduler entry that fails to start its job (RUNBOOK §6).
- **Actions minutes saved.** The weekly run took most of its 240 min.
- **Every connector is covered** by the per-connector egress logging and the 8% check, not just Shopify. A bare
  429 or 503 from any adapter counts as a block (`ingest.blocked`), so non-Shopify stores get refusal counts too.
- **Runner IPs aren't shown to be better or worse than other pooled egress.** On the same metric, stores that
  answered any 429: 29% from GitHub-hosted runners (`crawl-plan/backoff.md`) and 37% in A's run 1 from this
  environment's pooled egress (`A/real.md`). (The ~20% in section 2 is another metric: the store's *first* catalog
  request answered 429.) The reasons to move are one runtime and per-connector egress, not the runners' IPs.
- **Cost:** about +$1–2/month for the non-Shopify jobs, and about $4–6/month for each of the two NATs, mostly its
  static IP.

**Stays on GitHub Actions:** CI, the site deploy and issue-form handling. None of them contacts a roaster.
- **Build + gate + publish moves to Cloud Run** (the `build` job: verdicts, `coffeedata build`, `publish`, then
  `egress-check`). That keeps the weekly pipeline in one runtime, from crawl to the release in the lake.
- **The site deploy stays on Actions**, since GitHub Pages deploys from Actions. At cutover, `site.yml` gets a Tuesday
  schedule after the build (11:17 UTC). It renders the **served** release (it already reads only that), and takes over the
  facts-only public export and the Snowflake load from `weekly.yml`. None of these contacts a roaster.

One image (`ingest.Dockerfile`: the CLI, dbt and the registry seed, pushed to the app's Artifact Registry
repository, built with Cloud Build). Each job's task timeout is 240 min (the strict limit used in every sim).
maxRetries is 1 for the crawls (section 7.1), `discover`, `probe` and `enrich-week`, and 0 for the rest, Shopify's
default-egress arm included (`ingestion.tf` says why for each). The build is never retried because a second attempt
is a second build: a second release for the same week, the served pointer moved, `marts/` replaced. Any failed step of it, the publish included, fails the execution and emails the owner, who re-runs that step by hand
(RUNBOOK §5.1). A crawl that stops at its deadline exits 0 and
reports `deadline` in `job_manifests`, so only a crawl that died is retried. A second attempt of a failed Shopify,
WooCommerce or generic crawl would re-ask the stores that just refused, on the same static IP, so it stops unless the
first attempt never started (section 7.1), and the next slot picks up the rest (Shopify's 21:47 one, parked stores
only).

| Job | Command | Network | Scheduler (UTC) |
|---|---|---|---|
| `discover` | `discover osm overture --publish` (each source published on its own), `publish` | default | 1st of the month 03:17, and by hand |
| `probe` | `probe --stale-days 28 --deadline-min 100` (batches written as it goes), `publish` | default | Mon 07:17 |
| `crawl-shopify` | `crawl --connector shopify` (a re-run resumes) | **Direct VPC egress → Cloud NAT, one static IP** | Mon 09:17, resume 15:17 |
| `crawl-retry` | `crawl-retry --connector shopify` | **the same NAT IP** | Mon 21:47 |
| `crawl-woocommerce`, `crawl-generic` | `crawl --connector X` (a re-run resumes) | **Direct VPC egress → a second Cloud NAT, its own static IP** (section 9.1) | Mon 09:17, resume 15:17 (with Shopify), third pass 21:47 |
| `crawl-squarespace`, `crawl-square-online` | `crawl --connector X` (a re-run resumes) | default | Mon 09:17, resume 15:17 (with Shopify), third pass 21:47 |
| `merge` | `merge` | default | Tue 03:17 |
| `enrich-week` | `enrich-week --submit` | default | Tue 04:17 |
| `build` | `classify`, `build`, `publish`, `egress-check` | default | Tue 06:17 |
| `crawl-shopify-default-egress` | `crawl --connector shopify` | default | never: the confirmation run's control arm |

That is 20 Scheduler entries. They are anchored at the weekly baseline (Monday 09:17 UTC, as `weekly.yml` today),
and `ingest_schedule_enabled` switches all of them off for the confirmation run.

**The week (all UTC).** Every connector crawls on Monday, at the same time, so the release is stamped Monday (the
week's run_date) and published Tuesday: served data is at most 8 days old when the next release replaces it, as the
public contract (`latency`, `max_run_age_days` = 8) and `marketplace/LISTING.md` ("collected Mondays, published
Tuesdays") say. The earlier spread (connectors Mon–Fri, merge/enrich/build on Sunday) served data 6–13 days old.

| When | Entry | What | Done by (240-min limit) |
|---|---|---|---|
| 1st of the month 03:17 | `discover` | Overture and OSM discovery, publish | 07:17 |
| Mon 07:17 | `probe` | stale roasters' platforms (new ones first; stops starting at 100 min), publish | 11:17 |
| Mon 09:17 | `crawl-shopify`, `crawl-squarespace`, `crawl-woocommerce`, `crawl-square-online`, `crawl-generic` | every connector's crawl at once: 5 executions, one task and one instance each (Shopify on its NAT IP, WooCommerce and generic on the second, the rest on default egress) | 13:17 (each stops starting roasters at 225 min) |
| Mon 15:17 | the five `*-resume` entries | the same five jobs again: each resumes its own connector's roasters without an ok fetch this week | 19:17 |
| Mon 21:47 | `crawl-retry` and the four `*-retry` entries | the third pass: Shopify's parked stores, on the NAT IP (`crawl-retry`); every other connector's own crawl job again, on that job's egress, resuming every roaster without an ok fetch this week | Tue 01:47 |
| Tue 03:17 | `merge` | every connector's partition for Monday's week into the lake's tables | 07:17 |
| Tue 04:17 | `enrich-week` | `--submit`: Claude's candidates, once the week's merge is `done` (it waits for it until 05:47, then fails and emails: RUNBOOK §5.2) | 08:17 |
| Tue 06:17 | `build` | verdicts, build + gate, publish, egress-check | 10:17 |
| Tue 11:17 | `site.yml` (Actions, at cutover) | the site, the public export and the Snowflake load from the served release | |

Every crawl, its resume and crawl-retry write under the week's Monday (`connectors.week_of`), and the merge,
enrichment and build on Tuesday resolve the same Monday, so the merge finds each connector's partition. The gaps
between merge, enrichment and build are the ones the Sunday slots had (1 h, then 2 h).

**Five crawls at once.** They share no process and no instance: each job is its own Cloud Run execution (one task,
2 vCPU, 2 GiB, 240 min; `crawl-generic` 8 GiB since its OOM kill, section 7.1), so Monday 09:17 runs 5 tasks
(10 vCPU, 16 GiB), 6 if the probe is still running. A job's memory is set per job (`ingest_job_memory` overrides
the default in `local.ingest_jobs`). Each
writes only its own partition (`raw/connector=X/run_date=W/`), its own `job_manifests` attempt files and parked files
named by roaster (only Shopify parks: `PageBlocked` is Shopify's); the staging bucket is shared, but no two jobs write
the same path. Each job's `publish` uploads every staged lake file it finds, other jobs' included: a file another
job sent and removed meanwhile is skipped (it re-checks that the file still exists and asks the dataset which paths it
has, again on every retry), so the jobs' commits never conflict on content. Only crawl-shopify (and crawl-retry, in
the evening, alone) uses Shopify's NAT, so its ports are as before; crawl-woocommerce and crawl-generic share the
second NAT, two instances on their own gateway with the same per-VM port range. The roasters' sites are disjoint across connectors.

**The NATs' ports.** Shopify's jobs send all their traffic through the NAT, the lake reads too: DuckDB reads the hf://
lake with parallel range requests. The default of 64 static ports per VM most likely ran out in the confirmation run's
arm 2 ("Could not connect to server" on its first lake read), so the NAT uses dynamic port allocation, 1,024 to 8,192
ports per VM (endpoint-independent mapping off, as dynamic allocation requires). The second NAT has the same
settings, for the same reason. A job's first lake reads (the
registry state, this run's done and tried roasters, known product counts, blocked hosts) also retry a transient
connection error three times (`lake.retry_transient`, 2/6/18 s), never a missing file or a bad query. Keeping the
lake reads off the NAT would need a split egress (`PRIVATE_RANGES_ONLY` would move the store requests off the dedicated
IP too); not worth it unless ports run out again.

raw/ and parked/ live in a GCS bucket mounted at `COFFEEDATA_STAGING`. They are never published to HF (they aren't
lake tables), so parked progress survives between jobs and the merge empties raw/.

**Merged partitions are kept 30 days** (the owner's decision), under `archive/` in the same bucket:
`archive/raw/connector=X/run_date=W/merge=<batch>/<table>.parquet`, where `<batch>` is the merge's batch id
(`job_manifests.detail.batch`, and the lake files it wrote). The merge moves exactly the files it read, after
compacting them, so the archive holds those bytes, and the rows it wrote are those rows minus any the lake already had.
A lifecycle rule on the bucket (`ingest_staging` in `ingestion.tf`) deletes objects under `archive/` 30 days after
they are created; GCSFuse renames by copy and delete, so that is 30 days after the merge. Recovery is RUNBOOK §5.

Why a separate prefix, not the partitions kept in place with a marker: everything that decides what is unmerged
looks for `raw/connector=*/run_date=W/` (crawl resume and compaction, `PartitionLake.sources`, the merge's `present`,
the fetch-health check), so a kept partition would need every one of them, and the open branches that add more, to
check a marker, or it is merged twice, counted twice or crawled as unfinished. Moved out of `raw/`, a merged week
looks to all of them exactly as it did when the merge deleted it. `archive/` is not a lake table, so a publish
never sends it to HF and dbt's globs never see it. The move is file by file (`os.replace`): GCSFuse has no
directory rename without a hierarchical namespace, which the bucket doesn't have, and no chmod. Each merge gets its
own `merge=<batch>` folder, so a re-run merge (a late connector, or a resume after the merge) never overwrites an
earlier archive. Whatever else is in a partition was never merged (an arm's `slice=*/`) and is still removed, as
before. A local lake (no bucket) keeps `archive/` until it is deleted by hand.

Prefect is out for now: the jobs
are containers, so adding it later is a wrapper. Add it only if the dependencies outgrow time-based triggers plus
the manifest table.

### 7.1 When a crawl dies (crawl hardening, 2026-11-02)

On 2026-11-02 `crawl-generic` (696 roasters) was OOM-killed at 2 GiB about 7 minutes in ("The configured memory
limit was reached", signal 9), with no end row in `job_manifests` (attempt 20261102T091918-3caad3). Three things
change.

**Memory.** Measured on a fake generic crawl (local lake, `httpx.MockTransport`, 32 workers; tracemalloc and RSS
sampled every 0.5 s):

| Scenario | main: peak RSS | now: peak RSS |
|---|---|---|
| 400 stores × 80 product pages of ~300 KB | 1,061 MB, still rising at the end | 464 MB, flat after the first chunk |
| 64 stores with a ~20 MB sitemap each | 1,429 MB | 268 MB |
| 40 stores, one serving 400 MB product pages | 7,412 MB | 219 MB (that store fails, `ResponseTooLarge`) |

Memory grew across roasters, not on one page: every httpx response refers to itself through its stream (a
reference cycle), so each page body (bytes and decoded text) waited for Python's full garbage collection, and 32
workers' pages piled up between collections. `PoliteClient` now reads each body itself, breaks the cycle once it is
read, and caps it at 32 MiB decompressed (`COFFEEDATA_MAX_RESPONSE_MB`; by content-length first, else counted as it
is read): a bigger response fails that roaster's fetch, never retried, and a robots.txt over it is remembered as
unavailable for 15 minutes, like a 5xx. Sitemaps get 64 MiB (`sitemap.SITEMAP_MAX_BYTES`), since the protocol
allows 50 MB, and are matched lazily on their bytes, up to the URL limit, instead of decoding the whole file and
listing every `<loc>`. What remains is the chunk of 200 results held until it is written (the sawtooth in the
first row). `crawl-generic` runs with 8 GiB anyway, as the owner set by hand: whether 2 GiB is now enough is for the
logs of the next runs to show.

**The poison-pill guard** (`crashguard.py`). Before a roaster's fetch starts, its worker writes a marker,
`raw/connector=X/run_date=W/_inflight/attempt=<attempt_id>/<roaster>.json` in the staging bucket, and removes it
when the fetch returns; an attempt that ends normally removes its folder after its end row. So the folder of an
attempt without a `done` or `deadline` end row (only `running`, or `failed`: a crawl that raises now writes a
`failed` end row) holds the roasters in flight when it died. The next attempt of the connector's week reads them
first:
- a roaster in flight in one dead attempt is a suspect, fetched in a lane of its own, one suspect at a time beside
  the other workers. If the attempt dies again, at most one suspect is in flight, so the innocent roasters that
  happened to be in flight with the culprit the first time aren't in flight with it again;
- a roaster in flight in two dead attempts is quarantined for the week: a `fetches` row with status `crashed` is
  written before the first request, and every later pass of the week skips it (`crashed` is done, like `ok` and
  `unavailable`). Next week it is fetched as usual: the folders live in the week's partition, which the merge
  removes. `crawl --only <roaster>` fetches it anyway (RUNBOOK section 7).

`crashed` is raw contract 1.3.0. In dbt it is like `unavailable`: one store's problem, not the platform's or the
run's, so `run_completeness.has_catalog` is false and `run_ok_rate` and `adapter_ok_rate` leave it out; it is
attempted, so `run_is_complete` holds; `quarantined` is a column of `int_roaster_runs` and `run_completeness`, and
`mart_build_profile` counts it (`run_quarantined`, not banded). `dim_roaster`'s failure streak counts it as a
failed run, as it does `unavailable`. The markers are only created, written and deleted (GCSFuse refuses chmod),
and need no lock: one attempt of a connector runs at a time, and an arm's slice has its own folder. If the culprit
is memory piling up rather than one roaster, the second death quarantines at most the one suspect then in flight:
visible as a `crashed` row, and undone with `crawl --only`. An exception inside one roaster's fetch was already
that roaster's error (`ingest_one`); one outside it (in the worker) now is too, instead of ending the run.

**A third pass for every connector.** Shopify's evening pass stays `crawl-retry` (parked stores only, from their
blocked page, on the NAT IP): a store that refused all day isn't asked again. The other connectors park nothing,
so `crawl-retry` would have nothing to do for them; their evening pass is their own crawl job again (Scheduler
entries `crawl-<connector>-retry`, 21:47, default egress), which compacts, resumes the roasters never tried,
retries the failed ones, resumes any parked one, applies the guard and writes its `job_manifests` rows. That needs
no new job, image or alert. `crawl-retry` now writes `job_manifests` rows too (job `crawl-retry`, which never
counts as a landed crawl or towards `egress-check`), uses the guard, and resumes only its own connector's parked
stores (the `parked/` folder is shared).

**A faster resume: `max_retries = 1` for the non-Shopify crawls** (on their static IPs, WooCommerce's
and generic's, like Shopify's, retry only a pass that never started: below), rather than a midday pass. A re-run of
`crawl` is already a resume (it compacts the dead attempt's checkpoints and skips what is done), so Cloud Run's retry
starts it within a minute instead of at 15:17, and the guard makes the retry safe against the roaster that
killed the first attempt. A midday pass would wait up to 3 hours and add 4 more entries. The retry stays inside the
first attempt's window: it finds its execution's first start row in `job_manifests` (`detail.execution`, from
`CLOUD_RUN_EXECUTION` and `CLOUD_RUN_TASK_ATTEMPT`) and stops starting roasters 225 minutes after it, so it never
overlaps the 15:17 slot or the merge. Alerts count executions, not attempts
(`completed_execution_count{result="failed"}`): a dead attempt followed by a good retry is one succeeded execution
and sends no email. The dead attempt stays visible in `job_manifests` (a `running` row with no end row, and the
retry's `detail.dead_attempts`). A poison pill that kills both attempts fails the execution and emails once; the
15:17 resume quarantines it and goes on.

**A pass that never started: `max_retries = 1` for the static-IP crawls too** (Shopify's, `crawl-retry`, WooCommerce's
and generic's; #300). On 2026-12-07 and 2026-12-21 the staging mount failed before the container started, and with 0
retries the 15:17 pass was lost. A retry must still never re-ask stores that just refused the IP, so it first looks for
a `running` row from its own execution: written before the first fetch, its absence means no store was asked. No row:
the retry runs the pass. A row: it stops with `AlreadyStarted`, and the execution fails as it did with 0 retries.

**Rollout.** The confirmation run tests Shopify first (section 10). If it passes, Monday's ship moves all connectors
at once. The Actions weekly workflow is then turned off: its schedule is disabled and `workflow_dispatch` is kept,
including the rollback input. It stays in place for one week as a fallback, and a follow-up removes its crawl. The
cutover and rollback steps are in the runbook.

## 8. Pacing (per-connector config, from C)

`connectors.Connector` holds each connector's pacing:
- `rps`: the platform-wide request budget (Shopify: `SHOPIFY_RPS`; Squarespace: `SQUARESPACE_RPS`, from PR #98). The
  job records its limiter's stats (requests, 429s, pauses, deferrals) in `job_manifests.detail.<connector>_limiter`
  (`shopify_limiter`, `squarespace_limiter`);
- `shuffle`: stores in a shuffled order, seeded by connector and week, so the same stores aren't always the last
  ones asked (new in this PR);
- `deadline_min`: the crawl window, i.e. how long one job may start new stores, up to its time limit (225 of 240 min).
  It is a cap, not a spread: the main pass starts stores as fast as `rps` allows, and only the deferred rounds are
  spread out. A store still in a page backoff when the window closes is parked for crawl-retry.

"Spread the crawl over hours" is **anecdotal forum advice, not Shopify's** (research §3: Shopify publishes no
numbers). On shared egress, C's spread-out crawl at half the rate showed no drop in 429s: shards 0–4 had 19.4%
first-contact 429s, against 19.6% for A and 22.0% for B. Shards 5–6 dropped to 4.5%, but with a later hour and
longer gaps (section 2), so that is unexplained, not evidence for spreading. On a **dedicated IP**, our own rate
decides that IP's reputation. So the confirmation run tests full speed against a low rate on the dedicated IP
(section 10). If the low rate wins, it's a config change (`rps`), and a main pass spread over the window is the next
thing to test (Next).

## 9. Egress

- **Per connector, in config**: `Connector.egress` is `"dedicated"` for Shopify, WooCommerce and generic and
  `"default"` for the rest; in `ingestion.tf` each job's `egress` names which: `"shopify"`, `"woo_generic"` or
  `"default"`. The job records `detail.egress` (`dedicated` on either NAT; `egress_ips` says which IP). It's one
  design with a setting, not a different design per connector. Squarespace and Square Online stay on default egress
  unless their data shows otherwise.
- **Every run logs each egress IP and its refusals** in `job_manifests`: `egress_ips` lists every IP seen (at start,
  at end, and on blocks), and `refusals[ip, stores, refused]` counts first-contact refusals (429/430 before any page)
  per store, attributed to the IP its first block left from. A store's first contact is its first attempt in the
  run_date: a resume slot or crawl-retry never counts a store an earlier pass of the week already tried. The IP comes from `COFFEEDATA_EGRESS_IP` (a dedicated NAT
  IP is known in advance) or from `COFFEEDATA_EGRESS_ECHO_URL`, a plain "what is my IP" endpoint, never a store. That
  lookup is cached 60 s, since default egress can change IP between connections. With neither set, the IP is
  recorded as unknown.
- **The 8% check**: `coffeedata egress-check` flags an IP with more than 8% first-contact refusals on two production
  runs in a row (a run is a run_date: a main pass and its resume are summed into one; confirmation-run arms are
  left out), and the build job's execution exits non-zero, which emails the owner (`alerts.tf`, RUNBOOK §6).
  There is no automatic action.
- **Escalation, only if the data says so**: Cloud NAT with 1 IP, then N IPs, then a separate egress-swap job. Never
  rotate IPs to dodge limits.

### 9.1 A second egress IP for WooCommerce and generic (2026-11-02)

**Why.** SiteGround, the host behind many WooCommerce and generic roaster sites, answers Cloud Run's shared
default-egress pool with HTTP 202 and an `sg-captcha` challenge page. The same image through the existing NAT IP got
200 (test run 2026-11-02, execution `sg-diag-nat-5wb2v`). The owner's decision: crawl-woocommerce and crawl-generic,
and every pass of them (resume and evening retry: the same two jobs), leave from a **second** reserved static IP,
separate from Shopify's 34.172.156.113. Sharing Shopify's IP would mix two traffic profiles on the one identity
Shopify knows us by, and Shopify's crawl and these crawls run at the same time.

**How.** Cloud NAT translates by source: a gateway serves the subnets in its list, and its manually reserved IPs
are its own ("NAT IP addresses can't be shared between NAT gateways",
[Cloud NAT quotas and limits](https://cloud.google.com/nat/quota)). A Cloud Run job's Direct VPC egress names a
network and subnet, and any number of jobs can share a subnet
([Direct VPC egress](https://cloud.google.com/run/docs/configuring/vpc-direct-vpc)). So the job's subnet picks the
gateway, and the gateway picks the IP: a second subnet (10.8.0.64/26, beside Shopify's 10.8.0.0/26; jobs need a
/26), a second reserved address, and a second gateway on the **same** router (up to 50 gateways per router, same
quotas page), with the Shopify NAT's port settings. This is Google's static-outbound-IP recipe
([Static outbound IP](https://cloud.google.com/run/docs/configuring/static-outbound-ip)) done twice. `ingestion.tf`
maps each egress to its subnet and IP (`local.egress_nats`); the jobs' `nat` boolean became `egress` = `default`,
`shopify` or `woo_generic`.

**Alternatives not taken.**
- **A second IP on Shopify's gateway**: with `MANUAL_ONLY`, a gateway hands its IPs out across VMs and ports
  itself; nothing picks which IP a job gets, so Shopify's crawl could leave from the new IP.
- **Source-based NAT rules on Shopify's gateway** ([NAT rules](https://cloud.google.com/nat/docs/nat-rules-overview)):
  they match on IP ranges, so the second subnet is still needed, and the rule and the subnet would be changes to
  Shopify's NAT. A separate gateway leaves Shopify's subnet, IP and NAT untouched.
- **A second router or network**: works, but adds resources for nothing; one router already holds many gateways.

**Ports.** Each gateway has its own port pool on its own IP: the WooCommerce and generic crawls (two instances,
both on Monday's three slots) can't exhaust Shopify's ports, nor Shopify's theirs.

**Measurement.** Nothing changes in how egress is measured: `egress_ips` and `refusals` are per IP, so the new IP
gets its own rows in `egress-check` (no IP is listed in code or in its expectations). A first contact answered with
an `sg-captcha` challenge counts as a refusal (`http.CHALLENGE_STATUSES`), so if SiteGround challenges the new IP
too, `egress-check` flags it after two runs over 8%; the first week's WooCommerce and generic `ok` rates, against
earlier weeks, are the other check.

**After apply: SiteGround's allowlist.** The owner opens a SiteGround support ticket asking that the new IP
(`terraform output woo_generic_egress_ip`) be allowlisted for crawling, naming our user agent and robots.txt
compliance (RUNBOOK §2.1). Until SiteGround answers, the NAT IP alone is what got 200 in the test.

### Block-header logging (this PR)

Every 202, 403, 429, 430 or 503 response, and any other edge challenge (`http.is_challenge`: a `sg-captcha` header,
or `cf-mitigated: challenge`, on any status), robots.txt and redirects included, adds a record to its fetch row,
`fetches.blocks` (at most 20 per fetch). Each record holds: `at`, `status`, `host`, `path`, `server`,
`cf_mitigated`, `content_type`, `retry_after`, `cf_ray`, `x_request_id`, `egress_ip` and, from raw 1.4.0,
`sg_captcha`. That answers the research's open questions from our own logs:
- is a block a challenge, Cloudflare's (`cf-mitigated: challenge`, an HTML body, often no Retry-After) or
  SiteGround's (HTTP 202 with `sg-captcha: challenge`, run 2026-11-02), or a rate limit (JSON, `retry-after: 60`)?
- A challenge counts as a block and a first-contact refusal, and is never retried or deferred: it answers every
  retry the same way. On robots.txt it is no answer about the rules, whatever its status (a 401 or 403 with a
  challenge header included): nothing is fetched from the host for `ROBOTS_RETRY_AFTER`. A shared limiter never
  counts one as a success. Shopify's limiter pauses every Shopify request for 840 s on one and halves its pace for
  the rest of the run (PR #275); the others treat a block-status challenge as a block and any other as neutral.
- does it cluster by IP or by hour?

It also gives Shopify Support what it asks for: the UTC time, `x-request-id`, `cf-ray` and the source IP. Tested in
`tests/test_block_headers.py`.

## 10. Confirmation run (Cloud Run, before anything ships)

The question: does one dedicated NAT IP beat default egress for Shopify, and at which rate?

| Arm | Egress | Rate |
|---|---|---|
| 1 | Cloud Run default | full (`SHOPIFY_RPS`, as today) |
| 2 | one dedicated NAT IP | full |
| 3 | one dedicated NAT IP | low (0.5 req/s); not spread over the window (section 8) |

- **Comparable stores in every arm.** Split all Shopify roasters deterministically: a salted hash of the roaster's
  host into thirds (`crawl --slice k/3 --salt <salt>`), one per arm, so roaster_ids sharing a store stay in one arm.
  (Images before this commit hashed `roaster_id`; with today's salt 15 shared hosts fall in two arms.) Record the
  salt. A repeat draws new thirds with a new salt and a run_date of its own (RUNBOOK §3). `COFFEEDATA_ARM`, the network, the rps and the slice are recorded in
  `job_manifests.detail`. The exact commands are in the runbook.
- **The same conditions.** Lake history present in every arm. The slices are disjoint by store, so only a shared
  egress IP can couple two arms: arms 1 and 2 (different IPs) run at the same time, and arm 3 starts 30 min after
  arm 2 ends (the same NAT IP). Each arm writes to its own `slice=k-of-n` sub-partition, which the merge never reads,
  and an arm's `job_manifests` row never counts as the week's crawl (`control.landed`) or in `egress-check`.
- **Metrics per arm**, from `job_manifests` and `fetches.blocks`:
  - first-contact refusal share per IP, with Wilson 95% intervals;
  - ok share (ok stores over the slice's stores) with Wilson 95% intervals, refused, parked and wall time;
  - the share of blocks that are challenges (`cf_mitigated`, `sg_captcha`, or a 202) and that carry Retry-After.
- **Decision** (the same rules as RUNBOOK §3; shares, never counts, since the slices differ in size):
  - dedicated egress stays if arm 2's first-contact refusal share is below arm 1's with Wilson intervals that don't
    overlap, or if they overlap while arm 1's blocks are challenges and arm 2's aren't;
  - the low rate becomes the config (`rps`) if arm 3's ok share is above arm 2's with Wilson intervals that don't
    overlap, and arm 3 ended inside 240 min; otherwise full rate stays;
  - if the low rate wins but a whole week's Shopify crawl at that rate can't fit one job's limit, that is the trigger
    to revisit C.

### 10.1 Confirmation run results (2026-11-01)

The arms ran one after another (not arms 1 and 2 together, as planned) on image 7419da12, salt
`confirm-2026-11-01`, run week 2026-11-02. Shares with Wilson 95% intervals:

| | ok share | first-contact refusals | 429/430/503 | challenges | fetch window |
|---|---|---|---|---|---|
| arm 1, default egress, full rate | 349/351 = 99.4% [97.9, 99.8] | 4 = 1.1% [0.4, 2.9] | 0/0/4, all Cloudflare JSON 503s with retry-after, all recovered on retry | 0 | 5.5 min |
| arm 2, dedicated NAT IP, full rate | 363/364 = 99.7% [98.5, 100] | 0 [0, 1.0] | 0/0/0 | 0 | 3.9 min |
| arm 3, dedicated IP, 0.5 rps | 355/355 = 100% [98.9, 100] | 0 [0, 1.1] | 0/0/0 | 0 | 23 min |

Errors: arm 1, javamaster.com (404) and biggunscoffee.com (robots unavailable, closed); arm 2, kaldi.com (page cap).

- **Rule 1 (egress):** dedicated is directionally better, but the intervals overlap, so it isn't statistically
  shown. The arms ran about 2 h apart, so time of day is a confounder.
- **Rule 2 (rate):** the low rate gives no material gain at about 6× the time, so full rate stays.
- **Decision (owner):** keep the dedicated IP for Shopify: directionally better, about $4–6/month, and the stable
  identity that Web Bot Auth and Shopify's higher-limits form need. Every other connector stays on default egress.
- **Infra lessons:**
  - GCSFuse refuses chmod (fixed);
  - Cloud NAT's default of 64 ports per VM was exhausted by DuckDB's parallel HF reads (fixed with dynamic ports,
    1,024–8,192, and connect retries);
  - set `max_retries = 0` for crawl jobs.
- **C (daily shards) stays deferred:** on Cloud Run egress the refusal rate is already about 0–1%.

## 11. Closed and unavailable stores (this PR)

A closed store gets a fetch status of its own, `unavailable`, which is neither `error` nor a block (raw contract
1.2.0 lists the statuses: ok, error, unavailable). `http.Unavailable` is raised on:
- Shopify's closed-store page: a non-200, non-JSON answer to `/products.json` whose text says "This store is
  unavailable" or similar. The same words on a 200 page, or on another platform's page, are not that signature;
- a password-protected storefront (a redirect to `/password`);
- a robots.txt that disallows the whole site, not just the feed. Example: Big Guns, deactivated, 2026-10-31. A
  robots.txt that disallows only `/products.json` is still a robots block (`error`), and so is a robots.txt answered
  with 401 or 403 (often an edge challenge), which is retried, never `unavailable`.

- a redirect onto a shop that opted out (`http.OptedOutHost`). Nothing is asked of an opted-out shop, robots.txt
  included, on any hop: every job reads its addresses once (`roaster_list.opted_out_hosts`) and stops if it can't.
  Its addresses are every host its probes were sent on to, its subdomain at a site builder among them, and any host
  under one. A probe records a site that redirects there as `ok` with the redirect's status and no platform: it becomes
  an alias of that shop (or stays `pending`, when it points at an address the shop has left) and isn't asked again
  while the opt-out stands. The screen records `http_<code>`. One product page of a generic store that leads there is
  skipped, as a 404 is; the rest of its catalog is read.

An `unavailable` store:
- is done for the run: resumes and retry passes don't ask it again that week;
- counts as attempted, but `run_completeness` leaves it out of `run_ok_rate` and `adapter_ok_rate`, so closed stores
  don't fail the gate;
- is shown with its last catalog for up to 4 weeks with #63, then drops off.

A 404 or a DNS failure for the whole domain is left as `error` for now. One failed lookup can be transient, so it
should become `unavailable` only after two runs at least a day apart (follow-up 2). Tests: `tests/test_unavailable.py`,
and `test_unavailable_stores_do_not_count_against_the_ok_rates`.

No store in the local lake copy is `unavailable` yet (every fetch there predates the status), so the rule has no
held-out evaluation (CLAUDE.md): that is in Next, once weekly crawls have marked some stores.

## 12. Next steps from the research, and the secondary crawler

- **Web Bot Auth, then Shopify's higher-limits form** (Shopify changelog 2026-05-07: unsigned bots get the strictest
  limits). Ed25519 key, a key directory on our domain, `Signature-Agent` as a quoted string, then the form. Forum
  reports say registration takes days to weeks, and that a signature alone isn't recognized until the bot is
  registered. **Operator details are the owner's to supply**: the domain for the key directory, the contact address,
  and the bot page.
- **Honest UA** (done): `RegistryCoffeeBot/1.0 (+https://registry.coffee/bot; support@registry.coffee)`, with a bot
  page on the site (purpose, rate, opt-out). robots.txt groups for the old token, `coffee-data`, still apply, and a
  `Crawl-delay` is honoured up to 60 seconds between requests (http.MAX_CRAWL_DELAY).
- **The secondary crawler is a separate component**: draft PR #67 (`coffeedata pages`), for stores whose JSON feed
  refuses every request. Its rules: a transparent UA with contact, robots.txt respected, 3 s between requests, the
  first 401/403/429/430/503 or challenge stops the store, no CAPTCHA/login/403 bypass, facts only. It maps pages and
  per-product `.js` into the same raw shape, plus bodies. Its first pass found 255 of 926 best-run coffees (28%)
  across 14 stores. 4 stores passed with every field, and 503s stopped 6 of them. Those 14 stores were development
  data, so it needs a held-out, roaster-grouped score before it ships.
  - **The dbt `partial` gap, closed in this PR.** `fetches.partial` (nullable, raw 1.2.0) marks an ok fetch that
    read only part of a catalog. dbt lists what it read and keeps the products it didn't read as they were
    (`int_runs.is_current`). A partial week is never suspect and never enters the baseline. Before this, a secondary
    crawl cut off by a 503 (Coffee King 60 of 74, Artizan 61 of 160) could only be dropped. Tested by the dbt unit
    test `partial_runs_keep_unread_products_listed` and `test_a_partial_fetch_keeps_unread_products_listed`.
    `fct_price_event` reads removals and relistings against complete runs only (`int_runs.prev_complete_run`,
    `next_complete_run`), so it agrees with `dim_coffee.is_listed` (unit test `price_events_skip_partial_runs`), and a
    week's complete batch wins over a later partial one (`int_run_walk`). `known_products` ignores partial fetches,
    so a partial read never becomes a store's known size.
  - **Designed and approved for #67 (head `d7a671e`, which holds all of its code), but never built.** These are
    follow-ups (16–18), with no code here:
    - a 503 on `.js` parks `.js` like a 429, and the store continues on its pages;
    - `/collections/all` unioned with the sitemap for every store. Atlas was missing 39 of 41 coffees from its
      sitemap;
    - a store that stops mid-crawl lands as a flagged partial catalog (`partial = true`) instead of an error. That
      needs the `partial` status above.
  - The hook in B: refused stores are labelled in `fetches` and visible in `job_manifests`. The secondary crawler is
    one more connector job that reads them.
- **The Shopify API terms need a legal read.** The Shopify API Terms (updated 2026-10-07) bar using the API "to build
  any commerce or product index" and systematic data collection without the merchant's grant. That rules out
  tokenless Storefront API and Catalog MCP as primary sources on a plain reading, and the Ajax `.js` API is
  documented for themes. #67 uses `.js` per product. Get a legal read before relying on any of them, including
  #67's `.js` path.

## 13. Follow-ups

Done in this PR:
- **Burst rule (A's fix).** Only a store's first block in a run counts towards a platform-wide pause. Retries, page
  backoffs, deferred rounds, parked stores and the retry pass (`crawl-retry`) never count, and a 430 still pauses
  the platform. C's alternative passed known blockers in as `quiet_hosts` for its sweep. A's rule is simpler and
  covers both cases: the in-run repeats, and a retry pass, because `mode="retry_failed"` turns burst counting off.
  A store that blocked in an earlier job of the same run (a resume, crawl-retry) is read from `fetches.blocks` at
  the start, so its block is a repeat too; that replaces C's hand-passed `quiet_hosts`. A's real crawl went from 5
  false platform pauses to 0 with it. **It doesn't fix B's S2 weakness.** B's S2 sim
  (Shopify jobs only, one run each), before and after the fix:
  - parked by the first job: 429 → 468; ok after the first job and its resume: 929 → 927 of 1,070;
  - cooldowns: 17 → 16.

  The S2 losses come from a true IP-wide limit, not false trips. On a dedicated IP that limit is our own rate,
  which the confirmation run's low-rate arm tests.
- **`unavailable` status** (section 11) and **`partial`** (section 12), raw contract 1.2.0.
- **A first-ever run on an empty lake**, through the CLI: crawl → merge → build, with no history and no served
  release (`test_a_first_ever_run_on_an_empty_lake_crawls_merges_and_builds`).
- **Concurrent jobs on one staging bucket** (the confirmation run's arms): each arm compacts only its own slice
  sub-partition, and a publish skips a staged file another job already sent.
- **Cloud Run app service**: the service-level `scaling` block is in `ignore_changes` (a perpetual
  `manual_instance_count 0 -> null` diff on the live service).
- **Enrichment never submits without `--submit`**, even with `ANTHROPIC_API_KEY` and `COFFEEDATA_ANTHROPIC_API_KEY`
  set, via the CLI (`test_enrich_week_never_submits_without_the_flag_even_with_keys_set`).

- **Review fixes before the confirmation run** (PR #68's two reviews): a crawl stopped by its deadline exits 0
  and crawl jobs never retry in place (`max_retries = 0`); a store still in a page backoff at the deadline is
  parked, not dropped; `compact` is idempotent after a kill between write and unlink; arm crawls never land or feed
  `egress-check`; the arms split by host; bare 429/503 `FetchError`s count as blocks; only Shopify's closed-store
  page reads as `unavailable`; `fct_price_event` and `int_run_walk` handle partial runs. After arm 2's crash on
  its first lake read: NAT dynamic port allocation (1,024–8,192 ports per VM) and a short retry of a job's first
  lake reads on a dropped connection (section 7).
- **Re-review fixes (PR #68):** the RUNBOOK results query filters on salt and run_date and counts each arm's latest
  successful attempt, with a "re-running after a failed arm" procedure; `egress-check` counts a store's first contact
  once per run_date (not per process) and treats a main pass and its resume as one run, so a resume's refusers can't
  raise a false alarm; the `known_bodies` scan and crawl-retry's done query retry a dropped connection too.
- **DevOps review blockers (PR #68):** every job runs one image pinned by digest (`ingest_image`), since Cloud Run
  resolves a tag only when a job is created or updated; the cutover turns the schedule on only after `weekly.yml`'s
  schedule is gone from main and no arm is running; the jobs ignore the `client`/`client_version` a hand `gcloud`
  update stamps.

- **Crawl hardening** (section 7.1): the response cap and the response cycle fix behind `crawl-generic`'s OOM kill,
  the poison-pill guard and the `crashed` status (raw contract 1.3.0), a third pass for every connector, and Cloud
  Run retries for the non-Shopify crawls inside their window.

Next:
1. ~~**Confirmation run**~~: done 2026-11-01 (section 10.1). The dedicated IP stays for Shopify, at full rate.
2. **`unavailable` for a dead domain** (a 404 or DNS failure for the whole domain) after two runs at least a day
   apart.
3. **Under a true IP-wide limit**, count distinct stores blocking together even while they are in page backoff (B's
   S2 weakness). Measure it in the S2 sim, and only if the confirmation run shows an IP-wide limit on the dedicated
   IP.
4. **Refused stores skip to crawl-retry** once refused this week, instead of 3 backoffs per job (7 min each).
5. **Web Bot Auth + the higher-limits form**, once the owner supplies the operator details.
6. **Secondary crawler** (#67) as its own connector job, after a held-out, roaster-grouped score.
7. **The API terms legal read**, before any `.js`, Storefront API or Catalog MCP use.
8. **Conditional requests**: send `If-None-Match` and `If-Modified-Since` where an ETag is known, and log the share
   of 304s.
9. **Lock the control writes**, so two attempts can't race on `job_manifests`.
10. **Same-day connector schedule** (section 7): done; every connector crawls Monday 09:17 and the merge, enrichment
    and build run on Tuesday.
11. **Cutover PR** (RUNBOOK.md): disable `weekly.yml`'s schedule, keeping `workflow_dispatch`, and give `site.yml` a
    Tuesday schedule (11:17 UTC) plus the public export and Snowflake load. After one good week, remove `weekly.yml`'s crawl.
12. **Revisit C** only on its trigger ("Deferred: daily shards (C)").
13. **Roaster status as facts (Kimball; dbt review M3).** `dim_roaster` keeps descriptive attributes only: who the roaster is
    (name, site, platform, location). Status is business logic over run-dated outcomes, so it moves to facts
    downstream of the dims:
    - `fct_roaster_run`, grain roaster × run_date: ok, partial or unavailable, products, coffees, and whether the
      catalog was complete and accepted (not failed, truncated, suspect, partial or missing);
    - a status-history model derived from it (`valid_from`, `valid_to`, `is_current` per roaster), where `no_coffee`
      only follows a complete, accepted fetch with 0 coffees;
    - `public_roaster` keeps its public `status` column, sourced from that model instead of the dim, so the public
      contract doesn't change.

    `dim_roaster`'s status logic moves out in that PR, with its own real-lake comparison (it would change
    kaldi.com, steamshovelcoffee.com and sumerce.coffee, section 4).
14. **Internal contracts as ODCS YAML**, compared with `lake.SCHEMAS` so they can't drift (section 5).
15. **Job and Scheduler failure alerts** (DevOps review N1; done, RUNBOOK §6): a Cloud Monitoring alert on
    `cloud_run_job` failed executions (egress-check, build gate, a crashed crawl) and a log-match alert on Cloud
    Scheduler errors, both to the app's notification channel. No "missing release" policy: §6 says why.
16. **#67: a 503 on `.js` parks `.js` like a 429**, and the store continues on its pages.
17. **#67: `/collections/all` unioned with the sitemap** for every store (Atlas: 39 of 41 coffees missing from its
    sitemap).
18. **#67: a store that stops mid-crawl lands as a flagged partial catalog** (`partial = true`) instead of an error.
19. **Main-pass spread** for a low-rate connector: schedule store *i* at `t0 + window·i/n`, as the deferred rounds do,
    so a crawl can actually spread over its window. Only if the confirmation run's low rate wins.
20. **History cost of `int_fetch_product_inputs`** (dbt review M1): classify only each roaster's last ok fetch, as
    `registry.LAST_OK_PRODUCTS_SQL` does, instead of every ELT fetch in history. It grows weekly once ELT crawls land.
21. **`enrich.candidates` efficiency**: push the `keys` filter and the `limit` into SQL and stream rows, instead of
    reading every product version and classifying in Python.
22. **Held-out evaluation of the `unavailable` rule** (CLAUDE.md): count the stores it marks on the real lake and
    check each by hand while there are 50 or fewer; a full split-and-score if more. It waits for data: no store in the
    lake is marked `unavailable` yet.
23. **A merge deletes the arms' slice dirs** (re-review R5): `merge`'s `rmtree(partition)` takes `slice=*/` with it.
    Safe today (arms never land, and the RUNBOOK deletes the slices afterwards); skip `slice=*` subdirectories before
    slices are reused in a production week.
24. **`crawl-retry` has no `--slice`** (R6): an arm's deadline-parked stores could only be resumed into the
    production partition (it writes `job_manifests` rows since section 7.1, as job `crawl-retry`). The RUNBOOK forbids crawl-retry during a confirmation run;
    add `--slice` if arm resumes are ever wanted.
25. **`unavailable_reason` on 429/430/503 pages** (R7): a throttling or maintenance page containing "store is
    currently unavailable" reads as closed for the week. The closed-store page is a 402; exclude `BLOCK_STATUSES`
    from `closed_page`.
26. **Big, mostly non-coffee catalogs:** kaldi.com hit the 60-page cap (over 15k products, mostly equipment parts).
    Bound the cost of such catalogs without missing their coffees (for example a coffee collection or a
    product-type filter first, then the cap), measured on held-out stores (CLAUDE.md).

Before next week's scheduled Tuesday merge → enrich → build (PR #68's DevOps review; item 15 above is the first):

27. **Chain merge → enrich → build by completion, not fixed times** (N2). Done as a precondition (issue #84,
    `chain.py`): the schedule still starts each job, and `enrich-week` and the build job (`classify`, `build`) go on
    only once the latest attempts of the jobs before them are `done` and published in `job_manifests`, waiting
    until a deadline (05:47, 07:47 UTC) and failing the execution otherwise. The merge has no automatic retry and
    refuses to start over an attempt that failed or never ended. Still to do: start each job when the one before
    ends (Cloud Workflows, or one job running the chain), which removes the idle wait and the fixed slots; and a
    lock so two merges can't run at once (item 9).
28. **A service account per job class** (N3): only `enrich-week` and `build` can read `ANTHROPIC_API_KEY`; the crawl
    jobs, which parse untrusted roaster HTML, can't.
29. **Ingestion secrets apart from the app's** (N4): `INGEST_HF_TOKEN` (fine-grained to the dataset) and
    `INGEST_ANTHROPIC_API_KEY`, so rotating one after an ingestion incident never breaks the public app.
30. **A budget above the cost estimate** (N6): `budget_usd` was $5 against an estimated $5–8, so its alerts would
    always fire. Raised to $20 (RUNBOOK, Cost). Still to do: a billable-instance-time alert for the jobs.
31. **A dedicated Cloud Build service account** (N7) with only Artifact Registry write and log writing, not the
    default Compute SA.
32. **Base images pinned by digest** (N8): done, `python:3.13-slim@sha256:…` and
    `ghcr.io/astral-sh/uv:0.11.32@sha256:…` in both Dockerfiles, kept current by Dependabot. Still to do: Artifact
    Registry vulnerability scanning.
33. **An email when a crawl attempt died but its retry recovered** (section 7.1): today that execution succeeds and
    only `job_manifests` shows the dead attempt. A log-match alert on the retry's warning ("earlier attempt(s) this
    week died") would say so.
34. **Right-size `crawl-generic`'s memory** from the next runs' logs (peak memory per execution) now that responses
    are freed and capped; and, if RSS still climbs with a flat Python heap, try `MALLOC_ARENA_MAX=2` (glibc keeps
    per-thread arenas that 32 worker threads can fragment).

## 14. Fetch health (fetch-health)

The owner's requirement: keep Monday's crawl, and judge its fetches shortly after each pass, so we know that day
which roasters' fetches failed, came back empty or came back far smaller than usual, and whether a platform or our
image is failing as a whole. **It is a fetch-health check: it judges whether each fetch returned a catalog of
about the right size, not whether the data is good.** It never looks at which products came back or what they say,
so a fetch whose prices were wiped, whose products were swapped for others of the same count, or which was already
short in its first week passes it (the dq-audit of 2026-11-02 found each of these in real runs: 102 bogus price
events from wiped prices, 170 churn events at capped generic roasters, Onyx's first week at 249 of about 980). It
ships with the check, its list and the systemic alerts on, and re-fetching the listed roasters off, behind one
setting (below), so the week's output stays `main`'s until it is measured. Until now the only judgement was Tuesday's 06:17
`build`, after the merge. `coffeedata fetch-health` (`fetchhealth.py`) closes that gap for fetches. It never builds a
release, records a build or serves. It writes only its `job_manifests` rows and publishes them to the dataset, as
every job does, so a later pass on another instance (its own staging folder) reads the same verdict; a failed
publish is logged as a warning and never changes the verdict or its exit code.

**What it runs is the gate's fetch rules.** dbt builds `run_completeness` and `int_run_quality` (and the models they
read) into a scratch database (`build/fetch-health/`, its own `--target-path`) and runs three of the gate's singular
tests, with `--store-failures`, `--indirect-selection empty` and `NoNodesForSelectionCriteria` as an error:
- `run_ok_rate` and `adapter_ok_rate`, with the var `attempted_only` (only the roasters a pass has reached: one
  left for the resume slot is not a failure yet). Same thresholds; the weekly build never sets the var.
- `suspect_runs_need_review`: `int_run_quality`'s suspect rule (below half the median of the last 4 counted weeks),
  for the checked week (`as_of_run`): a week with no ok fetch yet never lists last week's unreviewed suspects.

The verdict, with no threshold of its own:
- **Systemic** (exit non-zero, so `ingest_job_failed` emails the owner, once a week per finding: the same scope on
  the same connectors found again by a later check is logged, not emailed): a platform below
  `adapter_ok_rate`'s floor (scope `connector`); two or more at once (scope `image`: what they share is the image, our
  code or its egress); the run below `run_ok_rate` with no single platform to blame (scope `run`, judged only when no
  crawl is running). A challenge has no scope of its own (below).
- **The list** (`repull` in the detail), per roaster, the rows a named gate rule counts as not ok, less partial
  fetches, and only those (see "Why a roaster is listed" below): `failed`, `empty` (ok with no products, for a roaster known to have a
  catalog: `run_completeness.catalog_ok`), `suspect`. Each entry records its rule by name (`rules`), and a challenged
  roaster its edge (`challenge`). A systemic platform's roasters are held back (asking a platform that refuses us again
  that evening helps nobody); an `image` holds back all. A challenged roaster is never held back. An unreached roaster and a closed store are left alone. The check itself changes no
  output, but a re-fetch changes which batch counts for a roaster-week (`int_run_walk`), so `is_current` and prices
  of the re-fetched roasters' products can change, which is why re-fetching ships off. CLAUDE.md step 9, measured by
  replay on the real runs (`eval/run_quality/README.md`): with re-fetch on, up to 346 products in a weekly run with
  history (2026-11-02, 11 roasters), an upper bound since a re-fetch can't be simulated offline. Off, as shipped: 0.
- A dbt error (a model or test that errored, was skipped or didn't run), or a test whose status and stored failing
  rows disagree (failing with none: never evaluated), is **no verdict**, not a failed fetch: the job fails and says
  so.

**Main's fetch states, each mapped on purpose.** `run_completeness` carries them (`partial`, `partial_reason`,
`quarantined`, `challenge`, from `int_roaster_runs` and `stg_fetches`):

| State on `main` | What the gate does with it | What the check does |
|---|---|---|
| `partial`: an ok fetch that read only part of the catalog (stopped by the deadline, a page block, a total it couldn't reach; its reason in `fetches.error`) | counts as ok when it has products; `int_run_walk` never makes it suspect or puts it in a baseline | **not a failure.** Listed apart (`partial`, with its reason), never a reason on the list, not even with 0 products (which `run_ok_rate` counts as not ok), never re-fetched by the check (a partial fetch isn't done, so the week's own resume passes read it again), never held back or systemic. Counted per connector (`by_connector.partial`). |
| `crashed` (quarantined by crashguard after crashing two attempts of its crawl) | left out of both ok rates (not `has_catalog`) | one store's problem with our crawler, not the platform's: listed apart (`quarantined`), never re-fetched (it is quarantined for the week), never systemic. |
| a challenge: an edge's anti-bot page instead of the catalog, a 202 among them (`stg_fetches.challenge` names the edge only when a recorded block does: `siteground` from the `sg-captcha` header recorded in `fetches.blocks` since raw 1.4.0, `cloudflare` from `cf-mitigated`; a bare 202 names none) | a failed fetch, counted by both ok rates | **An ordinary failed fetch** (the owner's decision, 2026-11-04), retried by the week's later passes: `failed` on the list, the edge named when known (`challenge`), never held back, counted in `by_connector.challenged`. No systemic scope and no threshold of its own: a platform it fails as a whole is `adapter_ok_rate`'s `connector` finding, like any failure. Persistent blocking is a separate follow-up (#110). |
| a refusal past the 5-minute wait cap (`http.MAX_STORE_WAIT`: a 429, 430 or 503, or a 5xx's long Retry-After, asked again no later than 5 minutes on, in the pass's next deferred round) | an error fetch, counted by both ok rates | `failed`, like any failure: a platform rate-limiting most of its stores is a `connector` finding (2026-10-28's Shopify 429s). Every later `crawl` pass of the week asks it again anyway. The cap also keeps a pass inside its deadline, so the 240-minute rule for a dead attempt (below) still holds. |

**How it reads unmerged output.** dbt's `lake()` globs never see `raw/connector=*/run_date=W/`. The check copies each
connector's compacted file and checkpoints (fetches and run_manifests only: every judged column comes from them and
earlier weeks) into `build/fetch-health/overlay/`, with every table's schema file, and lays it over the lake's own
files (`build.part`). Copies, not links: a crawl that starts meanwhile may compact its partition. Checkpoints are copied
before the compacted file, so a compaction in between duplicates rows (harmless: the judged columns are aggregates or
the latest batch) instead of losing them. Slice sub-partitions (confirmation arms) are never copied.

**How it's triggered: its own job, polled.** `fetch-health` is a Cloud Run job (8Gi, default egress, `retries = 0`: a
retry would find the check done and exit 0, hiding the alert), started every 20 minutes over Monday 10:07 to Tuesday
02:47 (one Scheduler entry, `7,27,47 0-2,10-23 * * 1,2`, whose other hours find nothing to judge). A poll with no
crawl attempt ended since the last check (by attempt id, recorded in the check's detail) exits in seconds. Otherwise
it judges every connector whose attempt has ended (`done`, `failed` or `deadline`) and leaves out one still running
(`running` in the detail), so each connector is judged within 20 minutes of its pass ending, and the run as a whole
once all have. An attempt with only a running row died, and counts as ended, once a later attempt of the same job and
connector has started (Cloud Run's retry, or the next slot), or once it is older than the jobs' 240-minute limit.
A poll that finds another check still running exits at once, so two overlapping checks never alert twice. A check's
own running row counts as dead 30 minutes after it started (`fetchhealth.CHECK_LIMIT`: a check takes minutes, its dbt
step about 70 s on the whole lake, and 30 minutes is also over the 20-minute poll interval), or once a later check has
started, so a killed check holds back one poll, not four hours. A `crawl --only` (its start row's detail says `only`)
or an arm is never a later attempt that marks a pass dead. A failed check (no verdict) runs again when another crawl
attempt ends, or with `--force`.
Rejected:
- *At the end of each crawl job's command*: the check builds `dim_coffee` (the classifier) like the build, which
  runs at 8Gi, inside crawl jobs mostly sized 2Gi with about 15 minutes left of their 240; Shopify's would read the lake
  through the NAT; its exit code would either fail the crawl execution (and, with the per-job retries of section
  7.1, re-run the crawl against a platform that is refusing us) or be swallowed, losing the alert.
- *One fixed slot after each pass's time limit* (13:22, 19:22): up to four hours late for a connector that finishes
  early, and it would mis-time any pass added later. Polling follows `job_manifests`, whatever the schedule.

**Why a roaster is listed.** Only when a named rule of the gate says its fetch was not ok: one of the gate's own dbt
tests, run by the check (`fetchhealth.GATE_TESTS`), never an ad hoc condition in Python. `fetchhealth.RULES` maps
each reason to its rule, and each entry records the rule (`rules`). All three judge the fetch, not the data in it:

| Reason | Rule (dbt test) | The rows |
|---|---|---|
| `failed` | `run_ok_rate` | the not-ok rows of its population: has a catalog, attempted, fetch failed (also counted by `adapter_ok_rate`); a challenged one names its edge |
| `empty` | `run_ok_rate` | the same population: the fetch succeeded with no products for a roaster known to have a catalog, less partial fetches (a partial one with 0 products is listed under `partial`) |
| `suspect` | `suspect_runs_need_review` | the test's failing rows (`int_run_quality`: below half the median of the last 4 counted weeks) |

Systemic findings name their rule the same way (`adapter_ok_rate` for `connector` and `image`, `run_ok_rate`). A new reason needs a gate rule first (a dbt test the build runs too), then an entry
in `RULES`; `test_every_repull_reason_is_a_named_gate_rule` holds the mapping to the tests, and an entry whose reason
isn't in `RULES` is never re-fetched. A check of the data itself (prices, content, duplicates) would be a separate
check with its own rules and its own evaluation, not a new reason here.

**Re-fetching is off.** One setting, the env var `COFFEEDATA_DQ_REFETCH` (`fetchhealth.REFETCH_ENV`), unset by
default and set nowhere in `ingestion.tf`, read by `crawl` and `crawl-retry` (`fetchhealth.refetch_enabled`: `1`,
`true`, `yes` or `on`). Off, neither pass reads the list at all, passes no `refetch` to `ingest.run`, and fetches
exactly what it would on `main`: the week's output is `main`'s
(`test_with_refetch_off_crawl_and_crawl_retry_ignore_the_repull_list`). The list is still written, in the
`fetch-health` row's detail, for the owner to read. **Turning it on requires CLAUDE.md's evaluation first**
(`eval/run_quality/README.md`): it changes how the batch that counts is chosen, and up to 346 products a week, over
step 9's 50, so steps 2 to 7 apply (a split grouped by roaster, labels, `main` against re-fetch on, on a sealed test
set). Its running total there is 0 while it is off.

**How a re-fetch happens, with re-fetch on.** Every later crawl pass of the week (`crawl` for its resume and third
slots, `crawl-retry`) adds to its work the `empty` and `suspect` roasters of its connector on the latest check that
judged that connector, less any fetched since that check and any `select_states` would no longer crawl (opted out,
no platform). A re-fetch reads the whole catalog: it gets no known product count, since its latest complete ok fetch
is the suspect one, and a Shopify short page would otherwise end the re-fetch at the same truncation. Its lake reads
go through `retry_transient`, and if they still fail the pass logs it and goes on without them. So a roaster listed
after the 09:17 pass is asked again at 15:17, and one still listed after the resume at 21:47. `failed` roasters are
on the list for the owner, but no hook is needed: with no ok fetch, every `crawl` pass asks them again anyway, and
`crawl-retry` deliberately doesn't (section 7.1: a store that refused all day isn't re-asked in the evening). Before
this, a crawl or resume skipped any roaster with an ok fetch that week, so an empty or short week could only be
neutralised with `override --action reject`, one roaster-week at a time. A re-fetch is a new batch of the same week;
`int_run_walk` counts the week's newest successful batch (a complete one over a partial one), so a good re-fetch
replaces a short one in `int_runs`, `is_current` and the release, and a failed re-fetch changes nothing. An owner's
override still wins: `use_batch` pins its batch and `reject` drops the week whatever was re-fetched
(`test_a_finished_pass_is_judged_with_the_gates_rules_and_lists_what_to_fetch_again` checks the newer batch counts).

**What it doesn't run, and why.** The catalog bands (`build_metrics_in_band`, and PR #82's
`fill_and_freshness_in_band`), `catalog_volume_vs_last_build`, the coverage claims and the public-table tests judge a
built catalog and release against recorded passing builds of complete weeks; mid-week, before classification and the
merge, they would compare half a week with whole ones. They stay in Tuesday's build. `run_is_complete` and
`latest_run_is_fresh` are about the finished week. PR #82's `run_manifest_mode_values` (a lake-level test on
`run_manifests.mode`, which `run_completeness` keys on) belongs in `GATE_TESTS` (#82 has merged; a follow-up).

Replayed on the three real runs in a local copy of the lake (counts only): 2026-10-26, no systemic problem and 67
listed (all `failed`; 58 of them Square Online, the 71.7% week); 2026-10-27 (a 44-roaster retry run), nothing;
2026-10-28, the mass Shopify 429s: `connector` shopify (14.1% of 1,062), Shopify's 912 listed roasters held back, 46
others listed (44 failed, 1 empty, 1 suspect). The dbt step took about 70 s on that lake. Those replays predate the
`challenge` and `partial` mapping; the 2026-11-02 replay with it is in `eval/run_quality/README.md`.

## 15. Reproducible releases

A release is reproducible when the same raw lake, stored verdicts and code build the same tables. Three tiers check
it, cheapest first: the cheap check runs on every change, the expensive one on demand or on a schedule.

1. **Every PR** (`tests/test_reproducible.py`, about 40 s): a fixture lake (the five recorded storefronts over two
   weeks, with probes, manifests, registry rows from two sources, a failed fetch, an override, verdicts, an
   enrichment and shots) is built twice through `coffeedata build`. The second build reads a copy with every file's
   rows, and every folder's files, in reverse order. Every model table is compared row for row (`except all` both
   ways), with only `release_build_id` left out (`quality.PER_BUILD_COLUMNS`). The lake holds a tie for every
   "latest" pick on purpose. Reading in another order is what exposes an order-dependent result, because two builds
   in the same order usually agree by luck. The second build also runs in another time zone (Asia/Tokyo). dbt's
   session is pinned to UTC (`dbt/profiles.yml`); without the pin, every timestamp
   cast to a date followed the machine's zone, and a rebuild on a laptop didn't match. The lake also holds a bag
   priced in CAD and a roaster outside the US, so #107's USD-only rules are built both times too.
2. **Every build** (`quality.record_build`): one `builds` row per release table, of kind `table_hash`, with its row
   count (`rows`), its content hash (`checksum`) and the hash method (`payload`, `row-md5-sum-v1`). Each row is
   encoded as DuckDB's JSON of its columns, in name order, without the per-build ones and with timestamps in UTC.
   The row's md5 is split into two 64-bit halves, and each half is summed over the table in a 128-bit integer. The
   table's hash is a sha256 over the method, the column names, the row count and the two sums. So it doesn't depend
   on row order, but it does change with every value, a list's order, a duplicate or missing row, and a renamed or
   added column. Doubles are hashed in DuckDB's text form, so two values that print the same hash the same.
   `coffeedata build-hashes [ID] [--against ID] [--verify]` prints a build's hashes and what a rebuild must match
   (`inputs`: run date, git sha, package versions, verdict model). It compares them with another build's, or
   re-hashes the release files in the lake, and exits 1 on a difference. The `builds` table has no contract, and
   the new rows use its existing columns, so no contract changes.
3. **On demand** (RUNBOOK §5.6): rebuild a served release from the dataset revision that published its record, with
   its code (the commit, or the image the build job ran), into a local copy. Then compare its hashes with the
   original's. Do it after a change to how the build decides, monthly, or in an investigation.

**What tier 1 found on `main`** (fixed here; every fix has its case in the test): with the ties in the fixture lake,
the two builds differed in 16 tables, from `int_runs` up to every public table. The fixes give each pick a total
order:
- the counted batch of a roaster-week (`int_run_walk`) and a roaster's last ok fetch (`dim_roaster`) break a tie in
  `fetched_at` by the later `batch_id`;
- the latest probe (`dim_roaster`), the registry's name, city and state (`int_registry`), an attempt's adapter, and
  (since #93) a partial run's reason and a challenged run's edge (`int_roaster_runs`), and a verdict's label
  (`stg_verdicts`) break a tie by the value picked. Of two verdicts stored in the same second, `coffee` wins
  whatever the other label, so a tie with `coffee` never removes a product; other ties go by the label
  (`not_coffee` before `unsure`);
- an enrichment breaks a tie in `extracted_at` by its other columns in turn (`stg_enrichments`);
- the registry's lake sources are listed alphabetically. `string_agg(distinct source, '+')` had no order, and on
  200k rows across four files DuckDB gave 9 different orders in 12 reads;
- `mart_dial_in`'s `best_*` came from `arg_max(x, rating)`, so equally rated shots gave arbitrary values, possibly
  from different shots. Now it is one shot: the highest rated, the latest of equal ratings, then `shot_id`. That is
  the rule `mart_bag` already stated, which now adds `shot_id` too.

`registry.STATE_SQL` (now the build's own models: `registry.state_models`) breaks ties as `dim_roaster` does, so the two still agree. On a copy of the real lake
(2026-11-04), none of the catalog picks had a tie, and no roaster had two lake sources. So the catalog doesn't change
(step 9 of CLAUDE.md: 0 products). One of the shot log's four coffee-and-grinder groups had equally top-rated shots
with different recipes. Built on `main` and on this branch, the fixture lake without its ties gives identical tables,
every one of them.

**Left as they are:** `run_completeness` reads `now()` only when a run has no attempt at all (the expected set is
then every roaster known before now). It feeds checks and metrics, never a release table. `latest_run_is_fresh` and
the volume and band checks read `today` and earlier builds, so a rebuild's verdict can differ from the original's
while its tables, and their hashes, don't.

**Follow-up:** a Cloud Run build records no `git_sha`, because the image has no checkout. Record the image digest
(and the commit it was built from) in the build record, so tier 3 doesn't need the execution's history to find the
code.
