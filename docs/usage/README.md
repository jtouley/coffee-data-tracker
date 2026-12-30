# Usage reports: the private dbt project and the pinned geo database

The analytics design's PRs 3 and 6: the reports built from the anonymous search, filter and click-out events the
collector stores (PR #167). Nothing here is public: the raw events, the geo files and every report live in the
private usage dataset and in `build/usage.duckdb`, which no public job opens.

## How it builds

`coffeedata usage-build [--log-file F] [--served | --catalog DIR] [--alerts-out F]` (`src/coffeedata/usage_build.py`):

1. Reads `config/geo.lock`, finds each locked file in `build/geo/` or copies it there from the usage dataset
   (`$COFFEEDATA_USAGE`, a local folder or `hf://datasets/jtouley/coffee-usage`, read only), and checks its sha256.
   A file that isn't the locked one stops the build before dbt runs.
2. Has [covenant](https://github.com/jtouley/covenant) build `dbt_usage/`, a dbt project of its own like
   `dbt_importers/`, with settings of its own (`dbt_usage/covenant.yaml`, `src/coffeedata/private_build.py`): models
   first, then every test, so a failing check never stops a report. dbt reads only the files this build was given, in
   `build/usage-build/`, which goes when the build ends; the database moves to `build/usage.duckdb` (the project
   refuses any other target). dbt's output goes to `build/usage-dbt.log`.
3. Prints counts only. With `--alerts-out`, writes the triage alerts for `python -m coffeedata.triage usage`: whether
   the reports were built and passed their checks and, when it ran, the search-text detector's ("N searches in week W matched the
   email pattern", never the text).

With `--alerts-out` it first reads the dataset's event file names for the newest stored day and writes the
`prod:usage-events` alert (is the collector storing anything?); with no event stored it stops there, since there is
nothing to build from. `.github/workflows/usage-health.yml` runs it each Tuesday and opens the triage issues
(docs/TRIAGE.md): until then nothing ran this command on a schedule.

`--served` reads the served release's `dim_roaster` and `dim_coffee` from the lake (`$COFFEEDATA_LAKE`, read only):
the ids clicks are checked against (`usage_click_ids_known`, warn; the command prints the names of the checks that
warned) and the vocabulary a query's words are checked against. The weekly run passes it. If they can't be read, the
reports are still built and `prod:usage-build` says so. `--catalog` names a folder with the two files instead.
Without either, no click is checked and every word counts as unknown, so every query needs 5 days.

## Models

| Layer | Model | Grain |
|---|---|---|
| staging | `stg_usage_events` | event (dedup by `event_id`), every raw column but the IP prefix |
| passing | `stg_usage_kept_copies` | event: the one copy that counts, as sent, with its prefix. Never stored |
| passing | `int_usage_blocks` | event: the block its prefix stands for (read only by `int_usage_location_agreed`). Never stored |
| staging | `stg_geo_ranges`, `stg_geo_cities` | the two locked geo files |
| staging | `stg_usage_catalog` | the served release's roaster and coffee ids and their words |
| staging | `ops_usage_build` | locked geo file: its release and sha256 |
| intermediate | `int_usage_location` | event: the place every geo row in its prefix's block agrees on |
| intermediate | `int_usage_vocabulary` | word |
| intermediate | `int_usage_events` | event: normalized query, source, location, bot flag |
| intermediate | `int_usage_event_places` | event: the place it may be reported under |
| marts | `mart_usage_page_views_weekly` | week, surface, device |
| marts | `mart_usage_search_terms_weekly` | week, query |
| marts | `mart_usage_filter_combos_weekly` | week, origin, process, state, in_stock, sort |
| marts | `mart_usage_places_weekly` | week, place_type, place (places named in searches) |
| marts | `mart_usage_sources_weekly` | week, source_kind, source, utm_medium, utm_campaign |
| marts | `mart_usage_locations_weekly` | week, country, region, city |
| marts | `mart_usage_city_facets_weekly` | week, country, region, city, facet, facet_value |
| marts | `mart_roaster_clicks_weekly` | week, roaster_id, surface, device, source, country, region |
| marts | `mart_coffee_clicks_weekly` | week, coffee_id |
| marts | `mart_click_context_weekly` | week, roaster_id, context_kind, context_value |

Between these, covenant writes a model for each step of a report's rule (`int_usage_*`), from the contracts in
`dbt_usage/contracts/`: each names its grain. None is SQL by hand, which `covenant lint sql` refuses. Some steps hold
searches as typed; they are in the private database only, as `stg_usage_events` is.

A build is handed its files, and `dbt_usage/contracts/handed_files.odcs.yaml` says what stands in those that are no
events. The models of `dbt_usage/models/passing` are ephemeral: dbt writes them into what reads them, so the prefix
stays in raw alone, and covenant keeps their rows out of logs, reports and tables of failing rows.

Thresholds (vars in `dbt_usage/dbt_project.yml`): a query, place, filter combination, source, medium, campaign or
click context is shown for a week only if it occurred on 3 distinct UTC days in the 90 days ending on the week's last
day (5 for a query with a word outside the release's vocabulary); a click context counts days with that roaster. A
city is named only with 50,000 people (GeoNames), events on 10 days in the window and 20 in the week, in a region
that passes; otherwise "other, <region>".

A count under 10 at one place is never shown, nor can it be worked out: other reports publish each week's totals, and a
reader knows these rules, so what is hidden mustn't tell anything either.

- Only a place with 50 events or more in the week is split, by page views or by a facet. The report shows every place's
  events, so which places those are is no news.
- Those places show their page views all together, or none does: one count under 10, of page views or of the other
  events, holds back every place's. The same when the smaller places leave one alone, or under 10 between them.
- A facet names the same values at each of those places, from the week's largest total down, and calls the rest '(other)':
  as many names as leave no cell under 10, at any of them or at the smaller places together. '(other)' is always two
  values or more. When not even the first value can be named, no place shows the facet that week.
- A week with one place, or with under 10 page views or other events in all, isn't reported by place: its totals would
  be that place's.

`tests/test_usage_floors.py` tries every way a small week's events can fall, with the floors at 3 and 6, against the
compiled models: no count under the floor is ever the only one that fits what is shown. The reports by surface, device,
source and query are totals over every place, and show any count.

Click ids are the collector's free text (up to 120 characters): `int_usage_events` keeps a roaster or coffee id
only when the served release has it, else `(unknown)`, so no report shows text a page sent as an id. Bots are left
out of every mart. The marts carry enforced contracts (every column typed
and described) but are never `access: public`.

**Location is a consensus, never a guess.** The collector keeps only the block (IPv4 /24, IPv6 /40), and a block can
hold DB-IP rows naming several places. `int_usage_location` reads every row inside the block: the city if they all
name one, else the region they all name, else the country, else nothing. DB-IP's "City (Neighbourhood)" names are cut
to the city first, so the neighbourhood is never shown.

**DB-IP's filler rows are unknown.** DB-IP fills IPv6 space it has no data for with rows placed at a registry's office
(RIPE NCC's Amsterdam, APNIC's South Brisbane, ARIN's Chantilly, AFRINIC's Ebene) or at "CH, Fribourg, Murten/Morat",
one row of which covers most of the IPv6 address space. They name no network's place, so the lookup reads them as it
reads a row with no country (`geo.is_filler`, the same rule in `int_usage_location`): an IPv6 row reaching across 16
or more /32s (a /28 or more: about 37,000 rows, 98% of them at those offices), or an IPv6 row at Murten/Morat of any size
(13,423 rows, for a town of under 10,000 people). That is 49,604 of 4,178,999 IPv6 rows. IPv4 rows are never filler.
Registry-office rows from /29 to /32 (e.g. 1,355 at Amsterdam City Centre, 943 at Chantilly) may be filler too, but
real networks sit there as well, so they are kept; they rarely matter, since a /40 inside one resolves to that row.

## Tests

dbt: enforced contracts on the marts and on every model covenant writes, a grain test on every model, the contracts'
lists of values on event, surface, device, sort and source (the collector's values), `usage_click_ids_known` (warn), `usage_events_are_fresh`
(warn, 3 days), `report_rows_meet_threshold`, `cities_meet_floors`, `no_city_with_query_or_roaster`,
`ip_prefix_only_in_location`, `search_text_looks_personal` (error, `store_failures` off), `usage_rows_without_event_id`
(warn), two volume bands (warn), and twelve cases over several models each, the location lookup among them
(`tests/usage_rules.yml`, run by `tests/unit_chain.py`). The gates check by meaning:
`no_city_with_query_or_roaster` lists every mart's columns (a renamed or new column fails until reviewed),
`report_rows_meet_threshold` also checks the source beside a roaster's clicks and a city, and `cities_meet_floors`
recomputes every cell from the events and fails when a small place is split, a large one is left out, places name
different values, a name or '(other)' isn't what was counted, or what is left over is one place's or under 10. The detector counts a phone number only as one is written
(one run of 7-15 digits, groups split by `-` or `.`, a leading `+`, a bracketed area code, or 3-3-4), and a card
only with 13-19 digits that pass the Luhn check, so "gesha 2023 2024" counts as neither.

pytest (`tests/test_usage_dbt.py`), on a synthetic raw dataset and a synthetic geo file: the build and the canary
(203.0.113.0/24, an invented town, `canary@example.com`): the prefix is in no table, the town is only "other,
Colorado", the detector fires with counts and the alert holds no text; each threshold and city rule fails on a
deliberately bad row; two builds (the second reading files and rows in reverse order, in Asia/Tokyo) give the same
rows; the lock and its sha check; byte-for-byte reproducible geo files; the lineage test (no public, served,
exported or contracted model is a usage model, and the main project names nothing from it); the public facts-only
guard (`dbt/tests/public_tables_are_facts_only.sql`) now refuses the usage columns.

The warn tests become errors as their comments say: freshness and the bands after 8 to 12 weeks of real traffic.

## The geo database

`config/geo.lock` names the pinned releases and their dates.

**DB-IP "IP to City Lite"**, a monthly CSV (7,777,816 rows in November 2026). Licence: **CC BY 4.0** ("You are free to
use this IP to City Lite database in your application, provided you give attribution to DB-IP.com", with a link back
on pages that display or use its results). Bundling and redistribution are allowed with attribution; the privacy
page and `docs/ATTRIBUTION.md` need "IP Geolocation by DB-IP" with a link (the beacons PR owns that text).
**GeoNames `cities500`** with `admin1CodesASCII.txt`, **CC BY 4.0**.

`coffeedata geo-update` prepares them (`src/coffeedata/geo.py`): DB-IP becomes a range table (`ip_start`, `ip_end`
as 32 hex digits, IPv4 IPv4-mapped; `country`, `region`, `city`; coordinates dropped; 58 MB); GeoNames becomes the
names of every place of 50,000 people or more (2 MB). Preparing one download twice gives the same bytes, so the
lock's sha256 can be checked by re-preparing. `--old-geo` prints how many stored events would change city.

**Not in git** (58 MB, and a new one monthly): the two prepared files live in the usage dataset under `geo/`, named in
the lock. The build copies them from there into `build/geo/` (ignored) and checks each sha256 before dbt runs.

**To pin new files: upload first, then the lock.**
1. Run the `usage-geo` workflow by hand on `main` (`.github/workflows/usage-geo.yml`). It downloads both sources,
   runs `coffeedata geo-update`, and adds the two files to the usage dataset with `coffeedata geo-publish`. It only
   adds: a name the dataset already holds with other contents is refused. That happens to a second run on a day when
   GeoNames changed between the two: pin the first run's lock, or run it again the next day. The same goes for a month
   whose files an older pyarrow wrote: 27 writes other bytes from the same download, so that month's stored files stay.
2. Open a PR that replaces `config/geo.lock` with the one in the run's summary.

The first lock was merged before its files were uploaded, so every weekly build failed until they were (issue #267).
GeoNames' download changes daily, so a locked GeoNames file can't be prepared again later: the dataset's copy is the
only one.

### What the consensus lookup resolves to

Measured on the November 2026 release, the first one chosen; not re-measured for later ones.

**IPv6, weighted by DB-IP's real rows** (filler left out; 4,129,395 rows): for each row, the level that the block
holding its first address resolves to. Rows stand in for the networks DB-IP tells apart, each counted once however
large, which is closer to traffic than address space. From `geo.consensus_levels(...)["ipv6_row_weighted"]`.

| Mask | City | Region only | Country only | Unknown | At least state | At least country |
|---|---|---|---|---|---|---|
| **IPv6 /40** (the collector's mask) | **13.0%** | 23.1% | 56.9% | 7.1% | **36.0%** | **92.9%** |
| IPv6 /48 (for comparison only) | 91.9% | 2.7% | 5.3% | 0.1% | 94.6% | 99.9% |

**For the owner:** at /40, about one IPv6 network in eight resolves to a city and about one in three to a state; at
/48, nine in ten resolve to a city. The mask stays /40, the owner's choice; this is the cost of it on this file.

Blocks by the level all their rows agree on (shares of blocks, not of traffic). "Shared" blocks hold two or more
rows, or one that covers it only in part: the only blocks where masking can cost precision. "All" adds the blocks one
row covers whole; it counts address space, so for IPv6 it is almost all filler (now unknown) and says nothing about
traffic.

| Blocks | City | Region only | Country only | Unknown |
|---|---|---|---|---|
| IPv4 /24, shared (364,284) | 12.2% | 36.5% | 48.2% | 3.2% |
| IPv4 /24, all (16,777,216) | 83.8% | 0.8% | 1.5% | 13.9% (mostly reserved or unallocated) |
| IPv6 /40, shared (346,065) | 10.8% | 30.3% | 54.3% | 4.7% |
| IPv6 /40, all (962,072,674,304) | 0.01% | 0.0% | 0.0% | 99.99% (filler and unallocated) |

The first version's "all" figure for IPv6 /40 (99.0% city) was one filler row's address space read as Murten.
Where rows disagree, the lookup abstains to the region or country instead of taking the first address's city.

### What first-address lookup would have cost (the first version), measured on the pinned file

| Prefix | Rows | Rows whose masked address finds another place | Addresses that move | Blocks with more than one place |
|---|---|---|---|---|
| IPv4 /24 | 3,598,816 | 336,278 (9.3%) | 1.16% | 333,989 of 16,777,216 (2.0%) |
| IPv6 /40 | 4,178,999 | 2,348,062 (56.2%) | under 0.0001% | 311,833 |
| IPv6 /48 | 4,178,999 | 230,372 (5.5%) | under 0.0001% | 224,388 |

"Addresses that move" weighs each row by its size, so it says little for IPv6, where most of the space is unused.
Row-weighted, **/40 moves a much larger share of DB-IP's IPv6 rows to another place than /48 does (56% against
5.5%)**: on this file, /40 does lose cities. The design's open question said to keep /48 only if /40 loses cities;
the owner has since chosen /40, so this is reported for the owner, not changed.

City names: GeoNames and DB-IP don't always name a place alike. 285,129 of DB-IP's 3,024,195 US rows (9.4%) are
named "City (Neighbourhood)"; cutting the neighbourhood raises the share of US rows matching a place of 50,000 or
more from **53.2% to 62.2%**. The big cities checked match (New York, Los Angeles, Chicago, Denver, Boston, San
Francisco, Honolulu); DB-IP's "Washington D.C." doesn't, so it reports as "other, District of Columbia". Other misses
with many rows (Ashburn, Doraville) are genuinely under 50,000. A miss only ever rolls a city up, never names a small
one.

How to read the city: where the IP block is routed, often the provider's hub or nearest metro. Trust state over city.
