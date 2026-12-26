"""What each internal contract's tables and columns mean, and the quality rules on them (raw_contracts.py puts
them into the generated ODCS contracts in contracts/internal/). tests/test_raw_contracts.py fails when a contracted column has no
description here, or a description names a column the lake doesn't have."""

from __future__ import annotations

TABLES: dict[str, str] = {
    "screens": "One screen of one discovery candidate's site: what it answered to robots.txt, the home page and one "
    "product page. Raw and append-only: nothing derived is stored, and a re-screen is a new row. Private: these "
    "places aren't in the registry, and the table is never exported or released.",
    "screen_products": "The products on the one catalog page a screen read, as the store listed them. Raw, "
    "append-only and private, as screens.",
    "screen_verdict_batches": "Claude's batches of undecided screens (screen_verdict.py): one row per screen sent, "
    "then one row when the batch is collected. Raw, append-only and private, as screens.",
    "screen_verdicts": "Claude's decision on one screen the rules left undecided, from that screen's stored evidence "
    "only: per model and prompt version (definition). Raw, append-only and private; never public.",
    "snapshots": "Every product a store listed at one fetch, coffee or not: one row per (fetch batch, product).",
    "bodies": "Product descriptions as text, once per distinct description (body_hash).",
    "fetches": "One row per fetch attempt of a roaster's catalog, ok or not, with what it asked of the store.",
    "run_manifests": "What an ingest set out to fetch, written before its first request: one row per roaster.",
    "job_manifests": "The control plane: one row when a job starts and one when it ends, per connector and week.",
    "enrichments": "Claude's extracted attributes per product description (llm rows; older lakes also hold rules rows).",
    "run_completeness": "Ops: one row per roaster the build's run should have tried, and how its fetch went "
    "(dbt run_completeness, as the build saw it).",
    "release_changes": "Ops: every row the build's public tables add, remove or change against the release served "
    "before it, with the reason (dbt release_changes); empty when nothing was served.",
    "product_decisions": "Ops: every product a store lists, coffee or not, as of its latest record, with the "
    "build's coffee decision, what decided it and why (dbt product_decisions).",
    "screen_scores": "Ops: each screened discovery candidate's tier under the roaster screen's rules, from its "
    "latest screen, with the reasons and the day it is due again. Provisional until the rules are scored on a sealed "
    "test; never public.",
    "mart_flags": "Ops: every flag a rule raised in the build, one row per rule and product, with its polarity, "
    "evidence and the product's summary: ready to remove, and its evidence group (dbt mart_flags).",
    "eval_prefilter": "Ops: each listed product the build's keyword filter change moves (newly excluded, or given "
    "back by a removed filter), with Claude's call on it (dbt eval_prefilter; eval/prefilter/README.md).",
    "eval_prefilter_summary": "Ops: eval_prefilter's plain counts, one row per direction (dbt eval_prefilter_summary).",
    "probes": "One probe of a roaster's site: whether it answered, the host it resolved to and the platform found "
    "there. Append-only: a re-probe is a new row.",
    "registry": "Roasters added to the registry by discovery (overture-<release>, osm) or by hand (manual), one row "
    "per record. Append-only: a later record of the same roaster from the same or another source is a new row.",
    "candidates": "The discovery source list: every place a discovery run read, roasters and cafes alike, one row per "
    "website domain and run. Recorded only: nothing is fetched from these sites until the place is in the registry "
    "or the owner flags it a roaster.",
    "verdicts": "Claude's verdict on whether a product version (stg_snapshots.input_hash) is a coffee, per model and "
    "definition version. Append-only: a new model or definition is new rows.",
    "verdict_batches": "Claude's batches of product versions to judge (verdict.py): one row per version sent, then "
    "one row when the batch is collected.",
    "run_overrides": "A person's call on one roaster-week's fetch (coffeedata override): accept a run the quality "
    "checks flagged, reject one, or pin which batch counts. Append-only: the latest per roaster-week wins.",
    "builds": "One file per dbt build: a row per dbt node, catalog metric, release table hash, ops table, release "
    "change count and artifact (kind says which), with the build's environment on every row.",
    "serving_log": "One row per serve, publish, rollback or re-export: which release customers got, when, why, from "
    "whom, and what it replaced.",
    "shots": "One record of an espresso shot, as the app, the MCP server or an issue form logged it. Append-only: a "
    "correction logs the same shot_id again, and a retraction is a record with deleted set. Personal data: private.",
    "equipment": "One record of a grinder, machine or basket. Append-only: an edit is a new record of the same "
    "equipment_id. Personal data: private.",
    "bags": "One record of a bag of coffee bought. Append-only: finishing, correcting or deleting a bag is a new record "
    "of the same bag_id. Personal data: private.",
    "usage_events": "One anonymous search, filter, click-out or page-view event from registry.coffee or "
    "app.registry.coffee, as the collector accepted it: private, append-only, never published. No identifier of a "
    "person, browser, device, session or page load; no full IP, user agent, cookie, or referrer path or query.",
}

_RUN = "The weekly run (the Monday of its ISO week)."
_SCREEN = "The screen these rows belong to (screens.screen_id)."
_BATCH = "The write batch: one per checkpoint of a job, shared by a fetch's row and its snapshots."
_ROASTER = "The roaster's normalized domain."

COLUMNS: dict[str, dict[str, str]] = {
    "screens": {
        "run_date": "The day the screen job ran.",
        "batch_id": "The write batch: one per checkpoint of the job, shared with its screen_products file.",
        "screen_id": "The screen: one visit to one place (a uuid). A re-screen is a new row with a new id.",
        "screened_at": "When the screen finished.",
        "roaster_id": "The place's normalized domain, as in candidates.",
        "state": "The US state the run screened.",
        "status": "What the site answered, in the probe's words: ok, blocked (robots.txt disallows us, or an edge "
        "challenged), unreachable, robots_unavailable, http_<code>, or pause_<code> (a 5xx that asked us to wait); "
        "or the screen's own no-answer statuses: timeout, budget_spent, error.",
        "refusal": "How the site, or its edge, refused us, if it did: robots_disallow, robots_401_403, challenge, "
        "http_429 or http_430. Nothing more was fetched from the host after it.",
        "http_status": "The home page's HTTP status, or a challenge's; null when nothing answered.",
        "final_host": "The host the home page was served from, after redirects.",
        "platform": "shopify or woocommerce when its catalog API answered; else the home page's marker with a "
        "question mark (wix?), or other.",
        "page_size": "The page size the product page was asked at; null when none was read.",
        "products_read": "Products on the one page read.",
        "page_full": "The page was full, so the catalog may hold more.",
        "page_timeout": "The product page timed out at every size tried.",
        "edge": "The edge that challenged us, from the challenge's headers: siteground, cloudflare or other.",
        "home_title": "The home page's title.",
        "home_text": "The home page's visible text, its first 50,000 characters.",
        "requests": "HTTP requests the screen sent, robots.txt, redirects and retries included (at most 6).",
        "bytes": "Bytes of the home page and product page bodies read.",
        "crawl_delay_s": "The longest spacing a host's robots.txt Crawl-delay gave this screen's requests, if any.",
        "duration_s": "Seconds the screen took.",
        "code_version": "The code that ran.",
    },
    "screen_products": {
        "screen_id": _SCREEN,
        "roaster_id": "The place's normalized domain.",
        "product_id": "The store's product id.",
        "handle": "The store's product handle or slug.",
        "title": "The product's title.",
        "vendor": "The product's vendor, as the store states it (Shopify).",
        "product_type": "The product's type, as the store states it.",
        "tags": "The product's tags (and categories, on WooCommerce).",
        "variants": "Each size or option: its title, grams, price and currency as stated, and whether it is "
        "available.",
        "body_hash": "A hash of the product's description text.",
        "body_text": "The description's text, its first 1,500 characters.",
    },
    "screen_verdict_batches": {
        "batch_id": "The Message Batch's id.",
        "state": "submitted (one row per screen sent) or collected (one row when its answers were stored).",
        "at": "When the batch was sent or collected (UTC).",
        "custom_id": "The screen sent (screens.screen_id); null on the collected row.",
        "model": "The model asked.",
        "definition": "The prompt's version: a hash of the prompt, the definition and the answer's schema.",
        "evidence_hash": "A hash of the evidence text sent; null on the collected row.",
    },
    "screen_verdicts": {
        "decided_at": "When the answer was stored (UTC).",
        "screen_id": _SCREEN,
        "roaster_id": "The place's normalized domain.",
        "evidence_hash": "A hash of the evidence text the answer is about.",
        "model": "The model that answered.",
        "definition": "The prompt's version the answer is under (screen_verdict.DEFINITION_VERSION).",
        "label": "roaster_online, not_roaster or unsure.",
        "reason": "Claude's one sentence of reason, at most 300 characters.",
    },
    "snapshots": {
        "run_date": _RUN,
        "batch_id": _BATCH,
        "fetched_at": "When the fetch started (UTC).",
        "roaster_id": _ROASTER,
        "product_id": "The store's product id.",
        "handle": "The store's URL handle for the product.",
        "url": "The product's page on the store.",
        "title": "The product's title as listed.",
        "platform": "The store's platform (shopify, woocommerce, squarespace, square_online, generic).",
        "vendor": "The store's vendor field.",
        "product_type": "The store's product type.",
        "tags": "The store's tags.",
        "image": "The product's first image URL.",
        "body_hash": "Hash of the description; its text is in bodies.",
        "variants": "Each bag size or option: variant id, title, price as the store states it (price_usd: the "
        "name predates currency), grams where known, availability, and currency: the price's currency as the store "
        "states it (ISO 4217), null when the store states none and before raw 1.6.0. dbt publishes USD prices only.",
        "is_coffee": "Whether the crawl's rules called it coffee. Null from an ELT crawl, which doesn't classify.",
        "published_at": "The store's latest publish time (Shopify only).",
        "payload_hash": "Hash of the store's raw product payload: tells a real change from a repeated fetch.",
    },
    "bodies": {
        "body_hash": "Hash of the description text.",
        "body_text": "The description as plain text.",
        "first_seen_run": "The run that first stored it.",
    },
    "fetches": {
        "run_date": _RUN,
        "batch_id": _BATCH,
        "fetched_at": "When the attempt started (UTC).",
        "roaster_id": _ROASTER,
        "adapter": "The catalog adapter used.",
        "status": "ok; error (any failure or block, retried in later passes); unavailable (closed store); "
        "crashed (not fetched: quarantined for the week after it was in flight in two attempts of its crawl that "
        "died).",
        "error": "The failure, when status is not ok; on a partial ok fetch, why it read only part of the catalog. From raw 1.8.0 (same columns as 1.7.0; rows written before it never have the prefix: see code_version), a failed fetch's error starts with why, as `[kind] `: dns, connection_refused, connection_reset, tls, connect_timeout, read_timeout, local_address or another transport_errors phase; deadline; disallowed (robots.txt); too_large; challenge_<status>; block_<status> (429, 430, 503); http_<status>. No prefix when no kind fits (never a `[none]` token). Count with regexp_extract(error, '^\\[([a-z0-9_]+)\\] ', 1).",
        "products": "Products the attempt read.",
        "coffees": "Coffees among them as the crawl counted them; null from an ELT crawl.",
        "pages": "Catalog pages (200 responses other than robots.txt) read.",
        "requests": "HTTP requests made, retries and robots.txt included.",
        "http_statuses": "Responses per HTTP status.",
        "retries": "Attempts after the first for one URL.",
        "rate_limited": "429 responses.",
        "duration_s": "How long the attempt took.",
        "code_version": "The code that made it (git sha).",
        "blocks": "Each refused or blocked response (202/403/429/430/503, or another edge challenge) with its diagnostic headers (sg_captcha from raw 1.4.0), egress IP, and the robots.txt copy it was sent under (robots: live or cached, robots_age_s; from raw 1.7.0).",
        "partial": "True when an ok fetch read only part of the catalog; null (complete) before raw 1.2.0.",
        "crawl_delays": "Each host whose robots.txt asked us a Crawl-delay: the value as written, the spacing used between its requests (the delay, at least 1 s, capped at 60 s; 60 s when it has no readable number) and whether the cap applied; null when none asked, and before raw 1.5.0.",
        "transport_errors": "Each request that got no HTTP response (the first 20): host, path, whether it was robots.txt, the phase it failed in (dns, connect_timeout, connection_refused, connection_reset, tls, local_address (no local address or port for the connection), connect, read_timeout, read, protocol...), the exception's class and its innermost cause's, its message (200 characters) and the egress IP; null when none, and before raw 1.7.0.",
        "robots": "The robots.txt each host's requests went by: live (fetched in this job; its time, HTTP status and, on the fetch that fetched it, a 2xx's body up to 500 KiB) or cached (a stored live copy at most 30 days old, used because the live file was unreachable: its time, status and age in seconds); null before raw 1.7.0.",
        "catalog_route": "How the catalog was read when not by its adapter's own path, and why: for example from the store's sitemap and product pages instead of its platform's API, or the other way round; null otherwise, and before raw 1.9.0.",
    },
    "run_manifests": {
        "run_date": _RUN,
        "manifest_id": "One ingest invocation.",
        "started_at": "When it was written, before the first request.",
        "roaster_id": _ROASTER,
        "status": "The roaster's registry status at that moment.",
        "platform": "The roaster's platform.",
        "adapter": "The adapter that will fetch it.",
        "mode": "full, sample, only or retry_failed; only a full manifest is the run's expected set.",
        "code_version": "The code that wrote it.",
    },
    "job_manifests": {
        "run_date": _RUN,
        "job": "discover (connector: the source, osm or overture), probe, crawl, crawl-retry, merge, enrich, "
        "fetch-health (the fetch-health check), classify (Claude's verdicts), build (the dbt build, its release and "
        "serve), screen (the roaster screen of one state's candidates; run_date is its day, not a week) or "
        "screen-verdicts (Claude's decisions on the screen's undecided places; run_date is its day).",
        "connector": "The connector (adapter) the job served, if any.",
        "shard": "The shard, if the job was sharded.",
        "attempt_id": "One execution of the job; its start and end rows share it.",
        "started_at": "When the attempt started.",
        "ended_at": "When it ended (null on the start row).",
        "status": "running (start row), done, deadline or failed. An attempt with only a running row died. A "
        "crawl or crawl-retry ends deadline only when its deadline stopped work: roasters it never started "
        "(skipped), catalogs it cut off mid-way (detail.stopped_deadline), blocked stores it parked "
        "(detail.parked_at_deadline) or stores not retried because their wait ends past it "
        "(detail.not_retried_at_deadline); one whose catalogs were read in part for another reason (a count that "
        "differs, a failed page) ends done, with detail.partial. Before manifest 1.3.0 a crawl said deadline for any "
        "partial catalog. A "
        "build is done when it passed and was served, failed when its checks failed or it crashed (detail.passed, "
        "detail.error). A screen is stopped when too many sites refused it (detail.stopped, detail.refusals).",
        "todo": "Roasters it set out to fetch.",
        "ok": "Roasters fetched.",
        "errors": "Roasters that failed.",
        "parked": "Stores parked mid-catalog for crawl-retry.",
        "skipped": "Roasters not started before the deadline.",
        "requests": "HTTP requests made.",
        "http_429": "429 responses.",
        "http_430": "430 responses (Shopify's IP-wide block).",
        "egress_ips": "The egress IPs the job's requests left from.",
        "refusals": "Per egress IP: stores contacted, and those that refused their first catalog request.",
        "code_version": "The code that ran.",
        "detail": "JSON: the job's own summary (arm, egress, rps, slice and salt for the confirmation run; only for a "
        "manual crawl --only; for a crawl, partial, partial_every_week, stopped_deadline, parked_at_deadline and "
        "not_retried_at_deadline; for "
        "fetch-health, its verdict on the week's fetches: systemic fetch failures, and the list of roasters whose "
        "fetch failed, came back empty or came back short, each with its reasons and the gate rules that gave them, "
        "plus the partial and quarantined fetches; for classify, its model and what it collected and submitted; "
        "for build, its build_id and whether it passed).",
    },
    "enrichments": {
        "extracted_at": "When it was extracted.",
        "roaster_id": _ROASTER,
        "product_id": "The store's product id.",
        "body_hash": "The description it was extracted from.",
        "method": "llm (Claude), or rules in older lakes.",
        "needs_llm": "The rules left the coffee incompletely described.",
        "origin_country": "Origin country as Claude wrote it (any spelling, or a list); dim_coffee maps it to ISO 3166-1.",
        "origin_region": "The region within the origin country, as Claude wrote it (free text, not mapped).",
        "producer": "Farm, washing station or producer.",
        "process": "washed, natural, honey, anaerobic or other.",
        "varietals": "The coffee plant varieties the roaster names (Gesha, SL28, ...), as Claude wrote them.",
        "elevation_masl_min": "Lowest growing elevation (m).",
        "elevation_masl_max": "Highest growing elevation (m).",
        "roast_level": "light, medium or dark.",
        "tasting_notes": "The roaster's tasting notes.",
        "is_blend": "The coffee mixes beans from more than one origin or lot, as the enrichment read the description.",
        "is_decaf": "Decaffeinated.",
    },
    "probes": {
        "run_date": "The day the probe was recorded under.",
        "batch_id": "The write batch the probe was recorded in.",
        "probed_at": "When the probe ran (UTC).",
        "roaster_id": _ROASTER,
        "status": "ok when the site answered; anything else (blocked, unreachable, robots_unavailable, http_<code>) is "
        "a failed probe, which never moves a roaster's host.",
        "http_status": "The HTTP status the site answered with, if it answered.",
        "final_host": "The host the site resolved to, after redirects.",
        "platform": "The store platform the probe found (shopify, woocommerce, squarespace, square_online, generic).",
        "robots": "The robots.txt copies the probe went by, as fetches.robots (raw 1.7.0; null in older files).",
    },
    "registry": {
        "added_at": "When the record was written (UTC).",
        "source": "Where the record came from (overture-<release>, osm, manual).",
        "roaster_id": _ROASTER,
        "name": "The roaster's name, as the source gives it.",
        "city": "Its city, as the source gives it.",
        "state": "Its US state, as the source gives it.",
        "locations": "The source's store count for its website.",
        "confidence": "The source's confidence in the place (Overture), if any.",
        "tagged_roastery": "The source tags a place of it as a coffee roastery.",
        "roast_in_name": "A place of it is a coffee place with roast in its name.",
        "opted_out": "The roaster asked not to be crawled.",
    },
    "candidates": {
        "added_at": "When the discovery run recorded the place (UTC).",
        "source": "The discovery source (overture-<release>, osm).",
        "roaster_id": "The place's normalized website domain.",
        "name": "The place's name.",
        "city": "The place's city, as the source's address gives it.",
        "state": "Its US state.",
        "website": "The website the source lists.",
        "locations": "The places the source lists with this website.",
        "confidence": "The source's confidence in the place, if any.",
        "tags": "Its places' tags: coffee_roastery, coffee_shop, cafe.",
        "roast_in_name": "A place of it is a coffee place with roast in its name.",
    },
    "verdicts": {
        "decided_at": "When the verdict was stored (UTC).",
        "input_hash": "The product version judged (macro product_input_hash, over the raw tags).",
        "model": "The Claude model that gave the verdict.",
        "definition": "The definition's version the verdict is under (verdict.DEFINITION_VERSION).",
        "label": "coffee, not_coffee or unsure.",
    },
    "verdict_batches": {
        "batch_id": "The Message Batch's id.",
        "state": "submitted (one row per version sent) or collected (one row when its answers were stored).",
        "at": "When the batch was sent or collected (UTC).",
        "custom_id": "The product version sent (verdicts.input_hash); null on the collected row.",
        "model": "The model asked.",
        "definition": "The definition's version asked under.",
    },
    "run_overrides": {
        "added_at": "When the override was recorded (UTC); the latest per roaster-week wins.",
        "roaster_id": _ROASTER,
        "run_date": "The weekly run the decision is about (its Monday).",
        "action": "accept (the week counts), reject (it never counts) or use_batch (batch_id counts for the week).",
        "batch_id": "The batch a use_batch override pins; null otherwise.",
        "reason": "The free-text reason the person gave.",
    },
    "builds": {
        "build_id": "The build (its time and the code's short sha).",
        "built_at": "When the build ran (UTC).",
        "run_date": "The run the build judged (as_of_run).",
        "git_sha": "The code that ran.",
        "invocation_id": "dbt's invocation id.",
        "kind": "What the row records: build, node, metric, table_hash, ops_table, release_change, artifact, draft or "
        "snapshot.",
        "unique_id": "The dbt node, metric, table, change key or artifact the row is about.",
        "resource_type": "The dbt node's resource type (node rows).",
        "checksum": "The node's manifest checksum, or the release table's content hash (table_hash rows).",
        "status": "The node's or the build's result (pass, fail, error, warn, success, skipped).",
        "failures": "The test's failing rows (node rows).",
        "rows": "Rows of the release or ops table (table_hash and ops_table rows).",
        "execution_s": "Seconds the node took.",
        "value": "The metric's value, or the release change count.",
        "payload": "JSON or text: the hash method, an artifact's content, a snapshot.",
        "ci_run_id": "The CI run, if built in CI.",
        "ci_run_url": "The CI run's address, if built in CI.",
        "dbt_version": "The dbt-core version that ran the build, from run_results' metadata; when no run_results "
        "file has one, the dbt-core installed where the build was recorded (null if none is).",
        "package_versions": "The key packages' versions (a JSON object).",
        "duration_s": "Seconds dbt took.",
        "verdict_model": "The verdict model dbt was given (null in older files).",
        "verdict_definition": "The verdict definition's version dbt was given.",
        "configured_image": "The ingest image the job was configured with (Terraform's ingest_image).",
        "rules_only_override": "The named override that let a build without checked verdicts pass; null in "
        "production.",
        "verdicts_in_flight": "Product versions still awaiting Claude's verdict, so classified by the rules.",
    },
    "serving_log": {
        "served_at": "When the release was served (UTC).",
        "action": "serve, publish, rollback or reexport (the served release again).",
        "build_id": "The build served (builds.build_id).",
        "run_date": "The run it judged.",
        "reason": "Why, as given.",
        "actor": "Who or what served it.",
        "previous_build_id": "The release it replaced.",
        "ci_run_id": "The CI run, if served from CI.",
        "ci_run_url": "The CI run's address, if served from CI.",
    },
    "shots": {
        "shot_id": "The shot's id, as the app, the MCP server or an issue form assigned it.",
        "logged_at": "When this record was written (UTC).",
        "deleted": "True on a record that retracts the shot.",
        "brewed_at": "When the shot was pulled (UTC).",
        "coffee_id": "The coffee, when matched to the catalog (dim_coffee.coffee_id).",
        "coffee_freetext": "The coffee as typed.",
        "roast_date": "The bag's roast date.",
        "grinder_setting": "The position on the grinder's own dial, as the person entered it.",
        "dose_g": "Ground coffee in the basket, grams, as the person entered it.",
        "yield_g": "Liquid espresso in the cup, grams, as the person entered it.",
        "time_s": "Shot time (s).",
        "water_temp_c": "Water temperature (C).",
        "brew_method": "How it was brewed. The app repeats the previous shot's method: the last shot of the picked "
        "open bag (else the newest open bag), else of that coffee; with no open bag, the person's last shot. "
        "With no such shot, or when a shot logged elsewhere gives none, it is espresso. A correction keeps the "
        "corrected shot's own method.",
        "rating": "The rating, 1 to 5.",
        "taste": "How it tasted (sour, balanced, bitter).",
        "is_milk_drink": "Drunk with milk.",
        "notes": "Free-text notes.",
        "user_id": "Who logged it; null on shots from before accounts existed, which are the owner's.",
        "grinder_id": "The grinder (equipment.equipment_id).",
        "machine_id": "The machine (equipment.equipment_id).",
        "basket_id": "The basket (equipment.equipment_id).",
        "bag_id": "The bag the coffee came from (bags.bag_id), when the person picked one.",
        "source": "What logged it (app, mcp, issue).",
    },
    "equipment": {
        "equipment_id": "Identifies the grinder, machine or basket; every record of it carries the same id.",
        "user_id": "Whose it is; null on equipment from before accounts existed, which is the owner's.",
        "logged_at": "When this record was written (UTC).",
        "kind": "grinder, machine or basket.",
        "name": "What the person calls it in the app (up to 80 characters).",
        "model": "Its make and model.",
        "scale_min": "A grinder's lowest setting.",
        "scale_max": "A grinder's highest setting.",
        "scale_step": "A grinder's step between settings.",
        "finer_is_lower": "A lower setting grinds finer.",
        "basket_dose_g": "A basket's rated dose (g).",
        "is_default": "The user's default of its kind.",
        "retired": "No longer in use; it stays so old shots still resolve it.",
        "notes": "Free-text notes.",
    },
    "bags": {
        "bag_id": "Identifies the bag; every record of it carries the same id.",
        "user_id": "Whose it is; null on bags from before accounts existed, which are the owner's.",
        "logged_at": "When this record was written (UTC).",
        "coffee_id": "The coffee, when matched to the catalog (dim_coffee.coffee_id).",
        "coffee_freetext": "The coffee as typed or read from the bag.",
        "roast_date": "The roast date printed on the bag, as entered or read from its photo.",
        "opened_on": "When the bag was opened.",
        "finished_on": "When the bag was finished.",
        "weight_g": "The bag's weight (g).",
        "photo_id": "The bag's photo (photos.photo_id).",
        "read_json": "What was read from the bag's photo (JSON).",
        "match_score": "How well the catalog match scored.",
        "deleted": "True on a record that deletes the bag.",
    },
    "usage_events": {
        "event_id": "A random version-4 UUID the page makes per event, or null when it sent none (the collector "
        "never makes one up); only for dropping a retried duplicate, never a visitor, session or page-load id.",
        "received_at": "When the collector received it (UTC), truncated to the hour.",
        "event": "page_view, search (results settled), filter_state (filters settled) or click_out (a link to a "
        "roaster's or coffee's store).",
        "surface": "Where it happened: a site page (landing, catalog, privacy, terms, bot) or the app (app_search: the "
        "bag page's catalog search; app_coffee: a coffee page's Shop link).",
        "release": "The catalog build the page was showing (its build id); null in the app.",
        "device": "phone or desktop, as the page judged it from its width.",
        "query": "The search text as typed, capped at 100 characters; not scrubbed. A dbt detector counts any that "
        "look like an email, phone or card number and alerts on the count, never the text.",
        "cities": "Catalog cities the page's parser read in the search text (no '@' or runs of 7+ digits).",
        "states": "Catalog states the page's parser read in the search text, as two-letter codes.",
        "origin": "The Origin filter (a country), or null for all (no '@' or runs of 7+ digits).",
        "process": "The Process filter, or null for all (no '@' or runs of 7+ digits).",
        "state": "The State filter (the roaster's state, a two-letter code), or null for all.",
        "in_stock": "The In stock filter.",
        "sort": "The Sort select: roaster, asc or desc (price per 100 g).",
        "results_n": "Coffees shown for the search and filters.",
        "zero_results": "Whether the search and filters found nothing.",
        "roaster_id": "A click_out's roaster (its normalized domain, the catalog's roaster id), as the page sent it; "
        "checked against the release in dbt.",
        "coffee_id": "A click_out's coffee, if the link was a coffee's: <roaster_id>:<the store's product id>.",
        "rank": "A click_out's position in the result list, from 1; null off a result list.",
        "source": "On a page load's first event only: utm (it had utm_* tags), referrer, direct or internal (one of "
        "our own hosts); null on every later event.",
        "referrer_domain": "The referring site's host name only (never its path or query); null unless source is "
        "referrer, or when the referrer had no usable host name.",
        "utm_source": "The landing URL's utm_source (lower-case, at most 40 of a-z 0-9 . _ -).",
        "utm_medium": "The landing URL's utm_medium, same rules.",
        "utm_campaign": "The landing URL's utm_campaign, same rules.",
        "ip_prefix": "The caller's IP masked at collection, before anything was written: IPv4 /24, IPv6 /40, as a "
        "network (203.0.113.0/24). Personal data: used only to derive country, region and city in dbt "
        "(int_usage_location) and for nothing else. The full IP is never stored or logged.",
        "bot": "A known bot's user agent, no user agent, or navigator.webdriver: excluded in dbt. The user agent "
        "itself is never kept.",
    },
}

_OPS_RUN = "The run the build judged (as_of_run, else the latest run)."
_OPS_BUILD = "The build that wrote it (builds.build_id, the folder's build=<id>): every row names its build."
COLUMNS |= {
    "run_completeness": {
        "build_id": _OPS_BUILD,
        "run_date": _OPS_RUN,
        "roaster_id": "A roaster the run should have tried.",
        "attempted": "The run has a fetch for it.",
        "ok": "An attempt in the run was ok.",
        "expected_from": "Where the expected set came from: manifest or reconstructed.",
        "adapter": "The adapter that counts for it in adapter_ok_rate.",
        "has_catalog": "It counts in the ok rates: not known to have no catalog, not unavailable, not quarantined.",
        "catalog_ok": "The run fetched it and got products.",
        "unavailable": "Found closed in this run (fetch status unavailable, no ok attempt).",
        "quarantined": "Quarantined in this run (fetch status crashed, no ok attempt): not fetched.",
        "partial": "This run read only part of its catalog.",
        "partial_reason": "Why it is partial; null otherwise.",
        "challenge": "The edge whose challenge it failed behind (siteground or cloudflare); null otherwise.",
    },
    "release_changes": {
        "build_id": _OPS_BUILD,
        "table_name": "The public table, or 'release' when the served release couldn't be read.",
        "item": "The row's key in that table; for a schema row the missing column or table.",
        "change": "added, removed, changed, schema or not_reconciled.",
        "reason": "Why, from the two releases and the build; unexplained when nothing shows why.",
    },
    "product_decisions": {
        "build_id": _OPS_BUILD,
        "coffee_id": "<roaster domain>:<store product id> (dim_coffee's key, for the ones that are coffee).",
        "roaster_id": _ROASTER,
        "product_id": "The store's product id.",
        "title": "The title as the store sent it (latest record).",
        "product_type": "The store's product type (latest record).",
        "url": "The product's page on the store, as sent.",
        "first_seen": "The first run with a record of it.",
        "last_seen": "The run of its latest record, which the decision is about.",
        "is_listed": "Its latest record is from the roaster's current run.",
        "input_hash": "The product version the decision is about.",
        "is_coffee": "The build counts it as coffee (dim_coffee holds it).",
        "classified_by": "claude (a stored verdict decided) or rules.",
        "verdict_model": "The verdict's model when classified_by is claude, else null.",
        "verdict_label": "Claude's stored label for the version (coffee, not_coffee or unsure), whether or not it "
        "decided; null without one.",
        "reason": "Why: verdict:<label> when Claude's verdict decided, else the rule that did: excluded:<rule>, sauce, "
        "sweets, drinks, coffee_words, country, demonym, coffee_type or signals:<n>; decision:<action> when the "
        "owner's decision overrides them. excluded:keyword:<field>:<phrase> names an owner's keyword filter.",
        "tags": "The store's tags on its latest record, decoded: what a keyword filter on tags matches.",
        "unfiltered_is_coffee": "The answer without the owner's keyword filters (Claude's verdict, else the rules).",
    },
    "eval_prefilter": {
        "build_id": _OPS_BUILD,
        "direction": "excluded (a filter newly takes it out) or restored (a removed filter gives it back).",
        "coffee_id": "The product the change moves.",
        "roaster_id": _ROASTER,
        "title": "The title as the store sent it (latest record).",
        "url": "The product's page on the store, as sent.",
        "input_hash": "The product version the change moves.",
        "prefilter": "The filter that moves it: keyword:<field>:<phrase>.",
        "verdict_label": "Claude's stored label (coffee, not_coffee or unsure), or null.",
        "claude": "Claude's call: coffee, not_coffee or no_verdict (none yet, or unsure).",
        "is_coffee_after": "The build's answer with this change.",
    },
    "eval_prefilter_summary": {
        "build_id": _OPS_BUILD,
        "direction": "excluded or restored.",
        "products": "Listed products the change moves in this direction.",
        "claude_coffee": "Of them, Claude calls coffee.",
        "claude_not_coffee": "Of them, Claude calls not coffee.",
        "no_verdict": "Of them, no verdict yet or an unsure one.",
        "back_in_catalog": "Of them, coffee with this change (restored products coming back).",
    },
    "screen_scores": {
        "build_id": _OPS_BUILD,
        "roaster_id": "The place's normalized domain, as in candidates.",
        "screen_id": "The place's latest screen, which the tier is from (screens.screen_id).",
        "tier": "suggested, review, dropped or not_screened.",
        "decided_by": "rules. Claude's decision (verdict) is shown, and never changes the tier until the sealed "
        "evaluation.",
        "reasons": "Signal codes behind the tier, such as named 8/9, own_vendor 8/8, origins 4 or serves:<phrase>.",
        "rule_version": "The version of the rules that gave the tier (screen_rules.RULE_VERSION).",
        "verdict_model": "The model whose decision is in verdict, when the latest screen has one; else null.",
        "verdict": "Claude's decision on the latest screen, if the rules left it undecided and it was asked: "
        "roaster_online, not_roaster or unsure. Shown, never applied.",
        "verdict_reason": "Claude's one sentence of reason for verdict.",
        "screened_at": "When the latest screen finished.",
        "next_due": "The first day the place may be screened again, from screened_at and never the clock.",
    },
    "mart_flags": {
        "build_id": _OPS_BUILD,
        "rule": "The rule that raised the flag (coffeedata.rules.RULE_TYPES).",
        "family": "The rule's family (classifier, catalog or listing): readiness counts distinct families.",
        "polarity": "supports (a removal), doubts (a removal) or restore, from the build's rule settings.",
        "direction": "The rule's direction (verdict_flip: added or removed); empty for a rule with one.",
        "coffee_id": "The product flagged.",
        "roaster_id": _ROASTER,
        "input_hash": "The product version its latest record is (the owner can decide by it).",
        "title": "The title as the store sent it (latest record).",
        "product_type": "The store's product type (latest record).",
        "evidence": "What the rule saw, as JSON (shown on the admin's Case page).",
        "evidence_key": "The evidence without the product's identity.",
        "evidence_hash": "A hash of the store and every flag's evidence_key on the product: a store's products with "
        "equal evidence group.",
        "decision": "The owner's decision the build applied (include or exclude), else null.",
        "classifier_is_coffee": "The classifier's answer for the latest version, before any decision.",
        "was_public": "In the served release's public_coffee.",
        "ready_flags": "Its removal is ready as far as the build can tell (supports from enough families, no doubt, "
        "no coverage problem); the admin adds the live check.",
        "coverage_problem": "This run failed to fetch the product's store although it has a catalog.",
        "supports_families": "Distinct families of its supports flags.",
        "doubts": "Its doubts flags.",
        "restores": "Its restore flags.",
        "public_rows": "Public rows a removal touches: its public_coffee row and its public_price_event rows.",
        "verdict_label": "Claude's stored label for the latest version, if any.",
        "classified_by": "claude (a stored verdict decided) or rules.",
        "reason": "Why the classifier answered as it did (stg_products.reason).",
        "url": "The product's page on the store, as sent.",
        "tags": "The store's tags (latest record).",
        "bag_sizes_g": "Each variant's weight in grams, as sent.",
        "prices_usd": "Each variant's price in USD (null when the store states another currency).",
        "description": "The description's text, first 2,000 characters.",
    },
}

# Columns the contract requires to be non-null although the Arrow schema allows null (every lake column is
# nullable, so older files read back): each is held by a quality rule below, and by a not_null test on its
# generated base model (dbt_reads_the_contract). Each is a column every writer of the table always sets: fetches
# (the fetch job), registry (cli discover/add, discover.py), probes (discover.probe), verdicts
# (verdict.collect), builds (quality.record_build), serving_log (quality.serve), run_overrides
# (quality.add_override), shots, equipment and bags (app/store.py, shots.record). Not deleted or user_id, which
# files from before those columns read back as null, and not serving_log.actor, which lineage.actor can't always
# name.
REQUIRED: dict[str, list[str]] = {
    "fetches": ["run_date", "batch_id", "roaster_id"],
    "registry": ["roaster_id", "added_at", "source"],
    "probes": ["run_date", "probed_at", "roaster_id"],
    "verdicts": ["decided_at", "input_hash", "model", "definition", "label"],
    "builds": ["build_id", "built_at", "run_date", "kind", "unique_id"],
    "serving_log": ["served_at", "action", "build_id", "run_date", "reason"],
    "run_overrides": ["added_at", "roaster_id", "run_date", "action", "reason"],
    "shots": ["shot_id", "logged_at"],
    "equipment": ["equipment_id", "logged_at"],
    "bags": ["bag_id", "logged_at"],
}

_SCHEMA_YML = "models/schema.yml"
_BASE_YML = "models/base/_base__models.yml"
_GENERATED_STAGING_YML = "models/staging/generated/_generated__models.yml"


def _base_rule(tables: list[str]) -> dict:
    """dbt reads each table only through its generated base model (coffeedata.dbt_codegen), whose enforced dbt
    contract holds the columns and types and whose tests hold required, unique and enum."""
    return {"id": "dbt_reads_the_contract", "tables": tables, "dimension": "conformity", "severity": "error",
            "rule": "dbt reads the table only through its base model, generated from this contract: a column "
            "missing or of another type fails the build", "engine": "dbt", "implementation": _BASE_YML,
            "enforced_by": "dbt " + ", ".join(f"base_{t}" for t in tables) + " (enforced contract)"}  # fmt: skip


def _required_rule(table: str) -> dict:
    """REQUIRED on a table dbt reads only through its generated base model: the base model's not_null tests."""
    cols = REQUIRED[table]
    return {"id": f"{table}_required_not_null", "tables": [table], "dimension": "completeness", "severity": "error",
            "rule": f"{table}." + ", ".join(cols) + " are not null: every writer sets them",
            "engine": "dbt", "implementation": {"file": _BASE_YML, "model": f"base_{table}", "columns": cols,
                                                 "test": "not_null"},
            "enforced_by": f"dbt base_{table} not_null"}  # fmt: skip


# Quality rules on each contract's tables, and what enforces each one. engine dbt names a file under dbt/ (a
# singular test) or a schema.yml test on model columns; engine pytest names a test; no engine means the writers
# hold the rule and it is stated as text. enforced_by names what enforces a dbt or text rule (a pytest rule's is its
# implementation). raw_contracts.py emits each as an ODCS quality rule on its tables.
QUALITY: dict[str, list[dict]] = {
    "screen": [
        _base_rule(["screens", "screen_products", "screen_verdicts"]),
        {"id": "writer_columns", "tables": ["screens", "screen_products"], "dimension": "conformity",
         "severity": "error", "rule": "the screen job writes exactly the contract's columns",
         "engine": "pytest", "implementation": "tests/test_screen.py::test_a_run_writes_exactly_the_contracts_columns"},
        {"id": "append_only", "tables": ["screens", "screen_products"], "dimension": "consistency",
         "severity": "error", "rule": "a run only adds files: no earlier file is rewritten, and a re-screen is a new row",
         "engine": "pytest", "implementation": "tests/test_screen.py::test_a_second_run_adds_files_and_rewrites_none"},
        {"id": "screen_keys", "tables": ["screens"], "dimension": "completeness", "severity": "error",
         "rule": "screens.screen_id is unique and not null, and roaster_id is not null",
         "engine": "dbt", "implementation": {"file": _GENERATED_STAGING_YML, "model": "stg_screens",
                                              "columns": ["screen_id"], "test": "unique"},
         "enforced_by": "dbt stg_screens unique, not_null"},
        {"id": "screen_values", "tables": ["screens"], "dimension": "conformity", "severity": "error",
         "rule": "screens.refusal and screens.edge are null or one of the contract's values",
         "engine": "dbt", "implementation": {"file": _BASE_YML, "model": "base_screens",
                                              "columns": ["refusal", "edge"], "test": "accepted_values"},
         "enforced_by": "dbt base_screens accepted_values"},
        {"id": "request_cap", "tables": ["screens"], "dimension": "conformity", "severity": "error",
         "rule": "a screen sends at most 6 requests, robots.txt and redirects included",
         "engine": "pytest", "implementation": "tests/test_screen.py::test_a_screen_never_sends_a_seventh_request"},
        {"id": "request_cap_recorded", "tables": ["screens"], "dimension": "conformity", "severity": "error",
         "rule": "no recorded screen shows more than 6 requests",
         "engine": "dbt", "implementation": "tests/screen_request_cap.sql", "enforced_by": "dbt screen_request_cap"},
        {"id": "private", "tables": ["screens", "screen_products", "screen_verdict_batches", "screen_verdicts"],
         "dimension": "conformity", "severity": "error", "rule": "the tables are never part of a release or an export",
         "engine": "pytest", "implementation": "tests/test_screen.py::test_screen_tables_are_never_released"},
        {"id": "verdict_writer_columns", "tables": ["screen_verdict_batches", "screen_verdicts"],
         "dimension": "conformity", "severity": "error",
         "rule": "submit and collect write exactly the contract's columns, and every label is one of its values",
         "engine": "pytest",
         "implementation": "tests/test_screen_verdict.py::test_submit_and_collect_write_exactly_the_contracts_columns"},
        {"id": "verdict_append_only", "tables": ["screen_verdict_batches", "screen_verdicts"],
         "dimension": "consistency", "severity": "error",
         "rule": "a run only adds files; a decision is never rewritten, and a new prompt version is new rows",
         "engine": "pytest", "implementation": "tests/test_screen_verdict.py::test_a_second_run_adds_files_and_rewrites_none"},
    ],
    "raw": [
        _base_rule(["snapshots", "bodies", "fetches"]),
        {"id": "fetch_status_values", "tables": ["fetches"], "dimension": "conformity", "severity": "error",
         "rule": "fetches.status is one of the contract's values",
         "engine": "dbt", "implementation": {"file": _SCHEMA_YML, "model": "stg_fetches", "columns": ["status"],
                                              "test": "accepted_values"},
         "enforced_by": "dbt stg_fetches accepted_values"},
        {"id": "fetch_keys_not_null", "tables": ["fetches"], "dimension": "completeness", "severity": "error",
         "rule": "fetches.roaster_id, run_date and batch_id are not null",
         "engine": "dbt", "implementation": {"file": _SCHEMA_YML, "model": "stg_fetches",
                                              "columns": ["run_date", "batch_id", "roaster_id"], "test": "not_null"},
         "enforced_by": "dbt stg_fetches not_null"},
        {"id": "writer_columns", "tables": ["snapshots", "bodies", "fetches"], "dimension": "conformity",
         "severity": "error", "rule": "a writer writes exactly the contract's columns",
         "engine": "pytest", "implementation": "tests/test_raw_contracts.py::test_ingest_writes_exactly_the_raw_contract"},
        {"id": "run_is_complete", "tables": ["fetches"], "dimension": "completeness", "severity": "error",
         "rule": "every expected roaster of a full run has a fetch",
         "engine": "dbt", "implementation": "tests/run_is_complete.sql", "enforced_by": "dbt run_is_complete"},
        {"id": "run_ok_rate", "tables": ["fetches"], "dimension": "completeness", "severity": "error",
         "rule": "the run's overall ok share is above its floor (unavailable and crashed stores left out)",
         "engine": "dbt", "implementation": "tests/run_ok_rate.sql", "enforced_by": "dbt run_ok_rate"},
        {"id": "adapter_ok_rate", "tables": ["fetches"], "dimension": "completeness", "severity": "error",
         "rule": "each adapter's ok share is above its floor (unavailable and crashed stores left out)",
         "engine": "dbt", "implementation": "tests/adapter_ok_rate.sql", "enforced_by": "dbt adapter_ok_rate"},
        {"id": "suspect_runs_need_review", "tables": ["fetches"], "dimension": "consistency", "severity": "warning",
         "rule": "a roaster's product count doesn't collapse against its baseline unless accepted",
         "engine": "dbt", "implementation": "tests/suspect_runs_need_review.sql",
         "enforced_by": "dbt suspect_runs_need_review (warn)"},
    ],
    "manifest": [
        _base_rule(["run_manifests"]),
        {"id": "job_start_and_end_rows", "tables": ["job_manifests"], "dimension": "completeness",
         "severity": "error",
         "rule": "a job writes a running row at its start and one end row (done, deadline or failed)",
         "engine": "pytest",
         "implementation": "tests/test_raw_contracts.py::test_control_rows_follow_the_manifest_contract"},
        {"id": "run_manifest_mode_values", "tables": ["run_manifests"], "dimension": "conformity",
         "severity": "error", "rule": "run_manifests.mode is full, sample, only, retry_failed or null",
         "engine": "dbt", "implementation": "tests/run_manifest_mode_values.sql",
         "enforced_by": "dbt run_manifest_mode_values"},
    ],
    "ops": [
        {"id": "ops_columns", "tables": ["run_completeness", "release_changes", "product_decisions", "mart_flags",
                                          "eval_prefilter", "eval_prefilter_summary", "screen_scores"],
         "dimension": "conformity", "severity": "error",
         "rule": "each ops file has exactly the contract's columns and types, and none is a release table",
         "engine": "pytest",
         "implementation": "tests/test_raw_contracts.py::test_ops_tables_follow_the_ops_contract"},
        {"id": "screen_scores_one_row_per_place", "tables": ["screen_scores"], "dimension": "uniqueness",
         "severity": "error", "rule": "screen_scores.roaster_id is unique and not null",
         "engine": "dbt", "implementation": {"file": "models/marts/_marts__models.yml", "model": "screen_scores",
                                              "columns": ["roaster_id"], "test": "unique"},
         "enforced_by": "dbt screen_scores unique, not_null"},
        {"id": "screen_scores_tier_values", "tables": ["screen_scores"], "dimension": "conformity",
         "severity": "error", "rule": "screen_scores.tier is suggested, review, dropped or not_screened",
         "engine": "dbt", "implementation": {"file": "models/marts/_marts__models.yml", "model": "screen_scores",
                                              "columns": ["tier"], "test": "accepted_values"},
         "enforced_by": "dbt screen_scores accepted_values"},
        {"id": "screen_scores_no_doubt_suggested", "tables": ["screen_scores"], "dimension": "consistency",
         "severity": "error", "rule": "a suggested place carries no reseller doubt in its reasons",
         "engine": "dbt", "implementation": "tests/screen_scores_suggested_has_no_reseller_code.sql",
         "enforced_by": "dbt screen_scores_suggested_has_no_reseller_code"},
        {"id": "one_row_per_roaster", "tables": ["run_completeness"], "dimension": "uniqueness",
         "severity": "error", "rule": "run_completeness.roaster_id is unique and not null",
         "engine": "dbt", "implementation": {"file": _SCHEMA_YML, "model": "run_completeness",
                                              "columns": ["roaster_id"], "test": "unique"},
         "enforced_by": "dbt run_completeness unique, not_null"},
        {"id": "change_values", "tables": ["release_changes"], "dimension": "conformity", "severity": "warning",
         "rule": "release_changes.change is added, removed, changed, schema or not_reconciled",
         "engine": "dbt", "implementation": {"file": _SCHEMA_YML, "model": "release_changes",
                                              "columns": ["change"], "test": "accepted_values"},
         "enforced_by": "dbt release_changes accepted_values (report only: never gates a release)"},
        {"id": "one_row_per_product", "tables": ["product_decisions"], "dimension": "uniqueness",
         "severity": "warning", "rule": "product_decisions.coffee_id is unique and not null, and every row has a "
         "decision and a reason",
         "engine": "dbt", "implementation": {"file": _SCHEMA_YML, "model": "product_decisions",
                                              "columns": ["coffee_id"], "test": "unique"},
         "enforced_by": "dbt product_decisions unique, not_null (report only: never gates a release)"},
    ],
    "enrichment": [
        _base_rule(["enrichments"]),
        {"id": "writer_columns", "tables": ["enrichments"], "dimension": "conformity", "severity": "error",
         "rule": "rows have exactly the contract's columns",
         "engine": "pytest",
         "implementation": "tests/test_raw_contracts.py::test_enrichment_rows_follow_the_enrichment_contract"},
        {"id": "accepted_attribute_values", "tables": ["enrichments"], "dimension": "conformity",
         "severity": "error", "rule": "process and roast_level take the dbt-accepted values",
         "engine": "dbt", "implementation": {"file": _SCHEMA_YML, "model": "dim_coffee",
                                              "columns": ["process", "roast_level"], "test": "accepted_values"},
         "enforced_by": "dbt dim_coffee accepted_values"},
    ],
    "usage": [
        {"id": "writer_columns", "tables": ["usage_events"], "dimension": "conformity", "severity": "error",
         "rule": "the collector writes exactly the contract's columns, and its coded columns only the contract's values",
         "engine": "pytest",
         "implementation": "tests/test_usage_collector.py::test_rows_follow_the_usage_contract"},
        {"id": "ip_prefix_is_masked", "tables": ["usage_events"], "dimension": "conformity", "severity": "error",
         "rule": "ip_prefix is an IPv4 /24 or IPv6 /40 network, never a full address, and no other column holds one",
         "engine": "pytest",
         "implementation": "tests/test_usage_collector.py::test_no_row_can_hold_a_full_address"},
        {"id": "query_capped", "tables": ["usage_events"], "dimension": "conformity", "severity": "error",
         "rule": "query is at most 100 characters",
         "engine": "pytest", "implementation": "tests/test_usage_collector.py::test_query_is_kept_as_typed_and_capped"},
        {"id": "no_identifier", "tables": ["usage_events"], "dimension": "conformity", "severity": "error",
         "rule": "nothing written or logged holds the full IP, a cookie or the user agent",
         "engine": "pytest",
         "implementation": "tests/test_usage_collector.py::test_canary_leaves_no_ip_or_cookie_in_the_lake_or_logs"},
    ],
    "discovery": [
        _base_rule(["registry", "candidates", "probes"]),
        _required_rule("registry"),
        _required_rule("probes"),
        {"id": "append_only", "tables": ["registry", "candidates", "probes"], "dimension": "consistency",
         "severity": "error", "rule": "a run only adds files: a re-probe or a later discovery record is a new row",
         "enforced_by": "the writers (Lake.write, Lake.write_partition write new files only)"},
    ],
    "verdict": [
        _base_rule(["verdicts"]),
        _required_rule("verdicts"),
        {"id": "label_values", "tables": ["verdicts"], "dimension": "conformity", "severity": "error",
         "rule": "verdicts.label is one of the contract's values",
         "engine": "dbt", "implementation": {"file": _BASE_YML, "model": "base_verdicts", "columns": ["label"],
                                              "test": "accepted_values"},
         "enforced_by": "dbt base_verdicts accepted_values"},
        {"id": "append_only", "tables": ["verdicts", "verdict_batches"], "dimension": "consistency",
         "severity": "error", "rule": "a run only adds files; a new model or definition is new rows",
         "enforced_by": "the writer (verdict.py writes new files only)"},
    ],
    "release": [
        _base_rule(["builds", "serving_log", "run_overrides"]),
        _required_rule("builds"),
        _required_rule("serving_log"),
        _required_rule("run_overrides"),
        {"id": "override_action_values", "tables": ["run_overrides"], "dimension": "conformity",
         "severity": "error", "rule": "run_overrides.action is one of the contract's values",
         "engine": "dbt", "implementation": {"file": _BASE_YML, "model": "base_run_overrides",
                                              "columns": ["action"], "test": "accepted_values"},
         "enforced_by": "dbt base_run_overrides accepted_values"},
        {"id": "serving_action_values", "tables": ["serving_log"], "dimension": "conformity", "severity": "error",
         "rule": "serving_log.action is one of the contract's values",
         "engine": "dbt", "implementation": {"file": _BASE_YML, "model": "base_serving_log",
                                              "columns": ["action"], "test": "accepted_values"},
         "enforced_by": "dbt base_serving_log accepted_values"},
    ],
    "app": [
        _base_rule(["shots", "equipment", "bags"]),
        _required_rule("shots"),
        _required_rule("equipment"),
        _required_rule("bags"),
        {"id": "personal_marts_are_erased", "tables": ["shots", "equipment", "bags"], "dimension": "conformity",
         "severity": "error", "rule": "every exported mart built from these tables is rewritten by delete-user",
         "engine": "pytest",
         "implementation": "tests/test_privacy.py::test_every_exported_mart_built_from_personal_data_is_erased"},
    ],
}  # fmt: skip
