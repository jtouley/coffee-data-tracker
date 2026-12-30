# dbt convention: `dbt/` and `dbt_importers/`

One set of rules for both dbt projects: the public one (`dbt/`, project `coffeedata`) and the private importers
one (`dbt_importers/`). New and touched code follows it. Existing code that doesn't is listed in
[section 12](#12-where-the-projects-stand); it is brought into line one reviewed change at a time, never in a
wholesale rewrite.

## 1. The owner's standing rules

These five are not up for discussion in a review. The rest of this file is how the projects keep them.

1. **ELT.** Ingest, enrichment and classify jobs only load. Every derived value (is it coffee, attributes, grams,
   status, prices per 100 g, flags) is computed in dbt, after raw. A value a crawler once recorded
   (`fetches.coffees`, `snapshots.is_coffee`, `variants.grams`) is an input, never an output. The site, the MCP
   server and the app read published models and re-derive nothing.
2. **Builds are idempotent and ingestion is immutable.** The same raw builds the same output, every time, and
   stored raw is never rewritten or deleted. [Section 2](#2-idempotent-builds-immutable-ingestion) says what that
   forbids.
3. **Every entity lives in a dimension, with flags.** Every entity seen in raw has a row in its `dim_` for good.
   An exclusion is a flag on that row (`is_coffee`, `is_alias`, `is_chain`, `opted_out`, `is_listed`,
   `is_publishable`), and facts carry the dimension's key and the flags they need. Rows are removed only in
   `mart_` and `public_` models, only by a `where` on named flags.
4. **Published outputs have contracts.** See [section 6](#6-contracts).
5. **Heuristics are measured, not argued.** A change to a rule whose quality is "how often is it right" follows
   the evaluation steps in [CLAUDE.md](../../CLAUDE.md); accuracy floors are only ever raised.

## 2. Idempotent builds, immutable ingestion

A dbt build is a function of the raw it reads, the repository at one commit and the build's vars. Run it twice on
the same three and every model has the same rows. A release can then be rebuilt and checked by anyone, a re-run of
a week changes nothing, and a difference between two builds always has a cause in raw, code or vars.

**Raw is append-only.** dbt never writes raw. A correction, an override or a deletion is a new record, and staging
picks the latest per key (`stg_bags`, `stg_shots`, `stg_run_overrides`). Nothing rewrites or deletes a stored raw
file: not a job, not a migration, not a fix for bad data. Bad data is superseded by a later record or held out by
a flag (`int_run_quality.counted`).

**What a model must not do:**

| Forbidden | Why | Instead |
|---|---|---|
| The wall clock: `now()`, `current_timestamp`, `current_date`, `today()`, dbt's `run_started_at` | Two builds of one lake differ by when they ran | A build var set once by `coffeedata build` (`as_of_run`, `today`), or a timestamp from raw |
| Randomness: `random()`, `uuid()`, `using sample` | Never the same twice | A hash of the row's key (`md5(...)`) |
| A pick with no total order: `row_number()`, `arg_max()`, `arg_min()`, `first()`, `distinct on`, `limit` whose `order by` can tie | DuckDB returns tied rows in whatever order it read them | End the `order by` with columns that can't tie (the key, or the value itself), and say so in a comment, as `stg_run_overrides` and `stg_verdicts` do |
| `any_value()` over values that can differ within the group | The same | `max()`, or `arg_max()` with a total order. `any_value()` is fine only where the group key decides the value (`body_text` by `body_hash`) |
| `list()` or `string_agg()` without `order by` | The list's order is the read order | `list(x order by x)` |
| The session's time zone: a timestamp cast to a date or to text without a zone | A rebuild on a laptop differs from CI's | State the zone (`at time zone 'UTC'`); `profiles.yml` also pins the session to UTC |
| Reading an earlier build's tables: the database file, `marts/`, a release, the lake's `builds` records | The output then depends on which builds ran before | Derive from raw. Two exceptions, below. covenant's `incremental` is no third: a row it keeps is the one a rebuild gives ([section 9](#9-materializations)) |
| dbt's own incremental models (`is_incremental()`) and snapshots | Their output depends on the state the last run left | A rebuild from raw, or covenant's `incremental`, which gives what a rebuild gives ([section 9](#9-materializations)) |
| A Python model that reads a file, the network or the clock, or iterates a `set` or an unsorted `dict` into its output | The same | A pure function over a SQL `*_inputs` model ([section 8](#8-python-models)) |

**The two exceptions**, both outside the release tables. A gate test may compare this build with earlier ones,
because that is what the gate is for: the volume check (`catalog_volume_vs_last_build`) and the anomaly bands
(`macros/metrics_out_of_band.sql`) find the earlier builds through `int_past_builds`, and read their metrics (`int_build_accepts`, `int_band_metrics`)
from the lake's raw `builds` records directly (`base_builds`). And what is about a change reads the served release: `release_changes`, a report-only model run after the gate, which
compares this build's public tables with it, and `flag_verdict_flip`. No model that feeds a release table reads either.

**The per-build columns.** `release_build_id` names the build a row came from, so it differs between two builds by
design (`quality.PER_BUILD_COLUMNS`). It comes from covenant (`COVENANT_BUILD_ID`, a hash of the code,
the settings and the lake files a build reads), not from the clock, and nothing else may differ.

**The test.** `tests/test_reproducible.py` builds one synthetic lake twice through `coffeedata build`. The second
build reads a copy with every file's rows, and every folder's files, in reverse order, in another time zone. Every
model must have the same rows in both, per-build columns aside. A view is evaluated when it is read, in the
reader's session, so each build's views are read in a session of its own time zone (UTC, then Asia/Tokyo) before
the two are compared. Only the models about the builds themselves are left out (`stg_builds` and what reads it for the
anomaly bands). The lake holds a tie for every "latest" pick on
purpose. A new pick gets a tie in that fixture.

## 3. Layers, folders and prefixes

| Layer (folder) | Prefix | Holds | Reads | Materialization |
|---|---|---|---|---|
| raw (the lake, outside dbt) | none | Append-only files from jobs | n/a | n/a |
| base (`base/`, generated) | `base_<table>` | One model per raw lake table dbt reads: the internal contract's columns, as read, with an enforced dbt contract and the contract's tests. No filter, no dedupe, no grain claimed | Raw, through `lake()`: the only layer that does | Table: a build reads each lake file once |
| staging (`staging/`) | `stg_<table>` | One model per raw table or config file: select, rename, cast, decode, null-key handling, dedupe to the table's natural grain (the latest record per id) | Base models, and config files | View; a table when two or more models read it or the read is remote, with the reason as a comment in `dbt_project.yml` |
| intermediate (`intermediate/`) | `int_<entity>_<what>` | What is true of the data, worked out by a rule: the classifier, extraction, bag weights, the run walk, suspect runs, the registry's picks, joins across entities | Staging, intermediate, seeds | Table; a view when one model reads it, named in `dbt_project.yml` |
| decisions (`decisions/`) | `dec_<entity>_<what>`; `flag_<rule>` for a rule's flags | What the owner, or a setting of the owner's, decides about that data: a roaster's status, its one store, what a chain is, the owner's include and exclude, the flags on a product, which roasters the crawl SLO counts | Decisions and every layer above, never a mart | Table |
| marts (`marts/`) | `dim_<entity>`, `fct_<event>`, `mart_<use>` | What a release holds beside the public tables: dimensions (one row per entity, ever), facts (one row per event), aggregates for one consumer | Decisions, intermediate, staging, other marts | Table |
| personal (`personal/`) | as marts | A person's own rows (shots, bags, equipment): never in a release, never public | Marts and earlier layers | Table |
| published (`public/`) | `public_<entity>` | Projections of dimensions and facts filtered by flags; no new logic | Marts only | Table |
| reports (`reports/`) | `rpt_<what>` | The steps of an ops report that compares this build's public tables with the served release's: the served tables as read, what moved, why. Built after the gate (tag `report_only`), never copied out | Anything, published models included | Table |
| ops (`ops/`) | `ops_<what>`; what is there now keeps its name | What the owner reads about a build: run completeness, the build profile, the crawl SLO, flags, release changes | Anything, published models included (to reconcile) | Table |

- Each project has one source system, so staging has no `stg_<source>__` double prefix.
- **The published layer** is any model read outside dbt: the open release (`public_*`), the marts served with a
  release (`quality.RELEASE_TABLES`) or exported for the app (`cli.MARTS`), and `importer_offers`. A served mart
  keeps its `dim_`, `fct_` or `mart_` prefix, because a rename breaks its consumers; what marks it as published is
  `access: public` and an enforced contract. A new open table takes `public_`, the prefix the ODCS contract and
  every consumer already use.
- **A decision is not a fact.** Staging and intermediate say what the lake holds, and give the same answer whoever
  owns the build. A policy the owner can change (a threshold, an exclusion, which id stands for a store) goes in
  `decisions/`, after them, so no cleaning step can depend on one: `covenant check` refuses an intermediate model that
  reads a `dec_` or `flag_` one.
- **A rule is written once, as a column.** What more than one model asks (which coffees are on sale now, which record
  is a product's latest, what the owner decided about it) is a column of the model that owns it, and the others read the
  column: `dim_coffee.is_retail_current`, `int_latest_records`, `dec_product_versions`. A macro holds a rule only
  where there is no such column to read: over the served release's older tables, or in the crawler, which renders it.
- **No upward refs.** Intermediate never reads a mart, and a mart never reads `public_`. Only the ops layer and its
  reports may, to reconcile. `covenant check` holds the order (`layers:` in `covenant.yaml`).
- A vocabulary that lives in code (`stg_importer_vocab`) is a covenant seed whose file `make contracts` writes from the code.
  A test fails while the file is behind.

## 4. Reading raw

In the public project raw is read through the `lake()` macro, and only by the generated base models; in the private
projects the staging contracts read the files themselves, by the raw contract. They read the folder covenant lays out for one build (`COVENANT_STAGED`: the local and the
Hub's files, one folder per table), which a plain dbt source can't name. Four raw tables are no part of the lake: a
build is handed each as one file, and the contract says by which variable (`dbtVariable`): `owner_decisions`,
`keyword_filters`, `roaster_list` (`config/roasters.csv`) and `chain_overrides` (`config/seeds/chain_overrides.csv` until a
published snapshot carries the owner's chain flags). No variable, no rows; a file it names that is missing or
can't be read stops the build (`tests/test_handed_files.py`).

### Generated from the contracts, or written by hand

**Generated** (by [covenant](https://github.com/jtouley/covenant), from the internal ODCS contracts in
`contracts/internal/`; `covenant.yaml` holds its settings): the base layer, `dbt/models/base/`. One `base_<table>`
model per raw lake table dbt reads, selecting every column the table's contract lists, and a properties file beside it:

- an enforced dbt contract, each column's `data_type` derived from the contract's type, nested types included,
  so a lake file whose columns or types differ from the contract fails the build;
- the contract's descriptions, word for word;
- tests derived from the contract: `required` -> `not_null`, `unique` -> `unique`, `enum` -> `odcs_check` (no value
  outside the contract's list; an empty one passes, as with `accepted_values`).

Every raw table dbt reads has an internal contract, so every one has a base model. The private projects
(`dbt_importers/`, `dbt_usage/`) are covenant projects of their own, each with its `covenant.yaml`: their raw tables
have a contract and no base model, since that would store what staging leaves out (the masked address).
Each generated file starts with a `Generated by covenant` header. Never edit one: change the contract (and
`lake.SCHEMAS`, when a column or type changes) and run `make contracts`.

**Generated from a model contract** (`contracts/models/*.odcs.yaml`): any model whose contract says what it is made of
(`source`, `filter`, `latest`, `grain` and the other words of covenant's
[contracts guide](https://github.com/jtouley/covenant/blob/main/docs/contracts.md)). For staging:

- `latest` has one row of each key win. Its `order` ends with the raw table's other columns, so records that tie are
  decided alike in every build. Without them two that tie and differ would stop the build.
- A record that says its thing was deleted is left out after the latest is chosen, so in a second model: `stg_shots`
  reads `stg_shot_records`.
- `leavesOut` names each raw column a table does without, so a new column in a raw contract is refused until somebody
  decides about it. A column taken as it is says only its name; its type and description are the raw contract's.

**Hand-written:** what is an algorithm or reads a file from outside the lake, each named with its reason in
`covenant.yaml` (`sql.exceptions`), and the models that have not been described yet.

**Drift fails CI.** `covenant generate --check` fails when a generated file differs from what is committed, or when a
file in a generated folder is one covenant doesn't write. `covenant check` fails when a model outside the base layer
reads the lake, reads a later layer without a reason in `covenant.yaml`, or when a contract's columns or types differ
from `lake.SCHEMAS`. `make lint` runs both, and so does `tests/test_generated_models.py`, there for the private projects
too, which also checks the types
dbt enforces against what DuckDB reads from a Parquet file written with `lake.SCHEMAS`.

Every raw table is also declared in a `sources:` block (description, columns from `lake.SCHEMAS` or the raw ODCS
contract, `loaded_at_field` for freshness), so lineage and docs reach raw. Whether dbt-duckdb's
`external_location` can express the multi-root read, and so replace the macros with `source()`, hasn't been
tested.
The release served now is read through covenant only: a model contract says `source: {served: <table>, mayBeGone: <why>}`
(`dec_previous_coffees`, `rpt_previous_*`), and `covenant_served` says of each such table and column whether it is
there. With nothing served, or a copy that is gone, such a model has no rows and the build goes on.

## 5. Keys, grain and tests

- **A description starts with the grain**: "One row per ...". Keys are named `<entity>_id`. A published table
  whose description is its contract's text, word for word ([section 6](#6-contracts)), is the exception: the
  contract says what the grain is.
- **Every model has a grain test** on the key its description claims.
  - A single-column key takes `unique` and `not_null` on the column.
  - A compound key takes covenant's generic test `unique_key` on the model:

    ```yaml
    data_tests:
      - unique_key:
          arguments: {columns: [roaster_id, run_date], may_be_empty: []}
    ```

    It fails on a key that more than one row has and on a null in any key column. A column that may
    legitimately be null is named in `may_be_empty`, with the reason beside it; two rows that share a null are
    still a duplicate. Without `may_be_empty` a null passes, so give it even when it is empty.
  - A model with a contract has its key there (`primaryKey`), and covenant writes the test
    ([section 6](#6-contracts)): `unique_key` for a row that is there twice, and `not_null` on each part for a null.
    Only a key with a part that may be empty has `may_be_empty`.
  - A table that holds one row has no key. Its contract says `grain: []`, and covenant writes the test (`one_row`), which
    also fails on an empty table.
  - A raw table whose rows can repeat has no key either. Its contract says why (`noKey`).
  - Never `unique` over `a || '|' || b`. A null part makes the whole expression null, and `unique` skips nulls, so
    the rows most likely to be wrong pass. It also reads `('a|b', 'c')` and `('a', 'b|c')` as one key.
- **A test holds this.** `tests/test_dbt.py::test_every_model_has_a_description_and_a_grain_test` reads the
  manifest and fails on a model with no description, no grain test, or a uniqueness test over a `||` key.
- **A grain that fails is reported, not weakened.** If a model has duplicates on the key it claims, the claim or
  the model is wrong: fix one, or record the failing test and its reason in the pull request. Don't add a
  `where`, a `distinct` or a wider key to make the test pass.
- **`severity: warn` needs a written plan** for when it becomes an error, beside the test (as `band_k` has in
  `dbt_project.yml`).
- Tests use `data_tests:` with `arguments:`. A rule across tables is a singular test in `tests/`.
- **A `ref()` inside a var check is declared outside it.** A test that does its work only when a build var is set
  (`{% if var('as_of_run') %} ... ref('run_completeness') ... {% endif %}`) starts with
  `-- depends_on: {{ ref('run_completeness') }}`. Without that line dbt sees the dependency only when the var is
  set, so lineage, `--select model+` and the build order would depend on runtime vars. The same goes for a ref
  inside a macro the test calls.
- **A test with nothing to judge says so.** dbt passes a test whose query gives no row, also when the var it needs is
  empty. Such a test gives `{{ covenant_not_evaluated('what is missing') }}` there, and before a query that needs rows
  to judge stands `covenant_judges_if` (without them it was not evaluated) or `covenant_skips_if` (without them there is
  nothing to do). covenant holds a build whose error test was not evaluated; one that warns is only named.
- **No silent drops.** A row-removing `where` in staging, intermediate, a dimension or a fact names a flag that
  stays visible downstream, or is a null-key filter with a warn test that counts what it removes.

## 6. Contracts

Every model is described by an ODCS contract, and dbt enforces it. The public tables' contract is
`contracts/public-catalog.odcs.yaml`; the others are in `contracts/models/`, one file for each layer or, for
intermediate, each subject (`runs`, `registry`, `coffees`, `build-history`). A contract says each table's words, columns and types, key, required columns, allowed values
and references. covenant writes the model's properties file beside its SQL from that (`make contracts`): an enforced
dbt contract, the descriptions word for word and a dbt test for each promise. So a change to one of these tables
starts in its contract, and the generated file is never edited. A contract also says how a table is made, where that can
be said without SQL: its `source`, which rows stay, which one wins, and what each column holds. covenant then writes the
SQL too, and there is no file by hand. `covenant check` fails on a table of these layers
that no contract describes, on a promise no test holds, and on a rule whose dbt test doesn't exist.

Settings of a contract, each a `customProperties` entry on the table or column it concerns, with its reason beside it:

- `keyMayBeEmpty`: the parts of a key that may be null (`mart_dial_in`'s `grinder_id` and `key`).
- `promises: warn`: a promise that reports and never fails a build (the crawl SLO's tables, `fct_shot`'s references).
- `reportOnly`: a table that tells the owner about a build and never holds one back (the ops models that dbt tags
  `report_only`).
- `expectedToChange`: a column that every week moves (`release_build_id`, `last_seen`), so a comparison of two builds
  leaves it out.
- `mayChange` and `mayLose`: how many of a served table's rows a new build may change or drop, when that is more than
  covenant's 1%. Over it a build that passed is held, and the release in use stays
  ([RUNBOOK](../ingestion/RUNBOOK.md)).

What a contract can't say stays in dbt: a rule across tables is a singular test in `tests/`, named in the contract's
`quality:` where it is a promise to the reader.

The products (`contracts/*.odps.yaml`) say who gets which contract: `coffee-data` is the open release, and
`coffee-data-internal` is what a release holds beside it, for the site and the app.

A change to a contract bumps its version; `covenant lint versions` says which part, against `main`. A breaking
change (a column removed, renamed or retyped) is a new major version, with a dbt model version for the migration
window.

## 7. Documentation

- Every model has a description in its contract ([section 6](#6-contracts)), grain first (the public contract's text
  excepted, [section 5](#5-keys-grain-and-tests)). The "why" stands in the comment above the table there, or in the
  SQL's header where a model has SQL by hand; dbt docs and catalogs don't read it, so the description has to stand alone.
- Columns: all of them on dimensions, facts and published models; keys and derived columns elsewhere. A column a
  model passes through is described in the upstream model's words.
- Sources are documented, and so are the small lists the build reads (`config/seeds/`, a contract for each in
  `contracts/models/seeds.odcs.yaml`).
- **Where the YAML lives.** dbt takes exactly one YAML entry per model: the file covenant generates beside its SQL.
  By hand are only the unit tests (`models/unit_tests.yml`, `models/crawl_slo.yml`).

## 8. Python models

Python gives a table's rows only by a rule that lives in `src/coffeedata` and that another component also runs
(ingest, enrichment, the registry, an eval), so the rule has one implementation. Nobody writes the dbt model: the
contract names the function, and covenant writes the model that calls it.

- `transforms:` in `covenant.yaml` lists the functions that a contract may name. Each is given a row and gives its row. The
  contract says `transform: {callable: <name>}`.
- The function is pure: no I/O, clock or network, and no order taken from a `set`. It takes and gives plain `dict`s, and
  lies in the module that has the rule, so that a change to another module works no row out again.
- Its columns and types stand in the contract alone, and each batch of rows is held to them.
- What it reads is a SQL `*_inputs` model with one row per distinct input, and small whole tables it names under `beside`.
- `incremental` in the contract keeps the rows whose input is as it was ([section 9](#9-materializations)).
- Pytest tests the function, since a dbt unit test can't mock a Python model.

## 9. Materializations

As in the table in [section 3](#3-layers-folders-and-prefixes). Every build re-derives everything from raw
([section 2](#2-idempotent-builds-immutable-ingestion)), but for the Python models. Those run a rule once per distinct
input, and most inputs of a week were there the week before, so they keep the rows of the build in use whose input is as
it was: `int_products`, `int_variant_grams`, `int_crawl_rule_coffees` and `int_screen_products`.

- **The contract says so, not the model**: `incremental: {from: <inputs model>, fingerprint: row_input_hash}`. covenant writes
  `<model>__pending`, the rows of the inputs model to work out, and the model reads that one alone.
- **An input that changed in any column is worked out again**, whatever its age. So the inputs model holds everything the
  rule reads (`int_product_rule_inputs`: the text, Claude's verdict and the keyword filters), and nothing else.
- **A change to the code has every row worked out again**: the package, the model, its contract, a macro, `uv.lock`.
- **A build is the same either way.** `coffeedata build --rebuild` works everything out once more and fails unless both
  give the same tables.
- `<model>__changes` lists what the build added, changed and removed. Only a report may read it.

## 10. Unit tests

Every SQL model with a rule (a `case`, a window, a non-key join or a filter) has at least one dbt unit test in
`unit_tests.yml`. A bug fix adds the case that reproduces the bug ([CONTRIBUTING.md](../../CONTRIBUTING.md)).

## 11. SQL style

Each pattern is written one way, the one [covenant's list](https://github.com/jtouley/covenant/blob/main/docs/sql.md)
gives, and `make lint` holds the public project to it (`covenant lint sql`, settings under `sql:` in `covenant.yaml`):

- a rule or a query stands in one place: a column or a model that others read;
- a model is one step. Its CTEs read tables, not each other: what a second step needs is a model of its own;
- a row is picked with `qualify row_number()` over an order that ends in a key, presence is `exists`, a choice is
  `case when`, a union is `union all by name`, and a join says what it is `on`;
- a figure is rounded with `covenant_round`, as it is written: half a cent goes up, on every version of DuckDB. A plain
  `round` of a DOUBLE goes by the value it stores, which is often a little less. The macro stops the build on a value that
  is not finite, so a divisor that can be 0 stands in `nullif(…, 0)`.

An exception names its model and why it is an algorithm. A model written by hand that a contract could describe is a
warning for now.

## 12. Where the projects stand

Measured from `dbt parse` manifests in November 2026. Met by both projects: `stg_`/`int_`/`dim_`/`fct_` prefixes
and layer folders, `data_tests:` with `arguments:`, rules in Python called by contract, full rebuilds from raw, documented and
tested seeds, raw never written by dbt.

Met by the public project since the change that added this file, and held by tests: a description and a grain test
on every model, no `||` keys (`tests/test_dbt.py`), var-gated refs declared (the same file). A contract, enforced
by dbt and with every column described, for every model of the marts, personal, public and ops layers
(`covenant check`).

Not yet met, each for a change of its own:

| Rule | What is open |
|---|---|
| 1.3 Dimension and flags | `dim_coffee` and `fct_price_event` filter out products that aren't coffee and alias roasters instead of flagging them; no dimension holds every product. What is public is a flag (`dec_roaster_state.is_public`, `dec_market_coffees.is_public`) |
| 1.1 ELT | `dim_roaster.status` still reads the crawl's recorded coffee count where there is one (`docs/ingestion/DESIGN.md` follow-up 13) |
| 3 Layers | `mart_build_profile`, `mart_flags` and the crawl SLO's two are ops tables under mart names; no model sets `access: public` |
| 4 Reading raw | Neither project declares `sources:`; in the public project the generated base models (`base/`) are the one place raw is read. `mart_build_profile` and six intermediate models (over snapshots: `int_snapshots`, `int_listed_tags`, `int_uncounted_records`; over builds: `int_past_builds`, `int_build_accepts`, `int_band_metrics`) read raw (its base models) outside staging, and so does the test `catalog_volume_vs_last_build` |
| 5 Grain | `dbt_importers` still builds compound keys with `\|\|`, and has no `unique_key` test yet. `stg_probes` drops `batch_id`, the only column that tells two probes of one roaster in the same second apart, so its grain test on (`roaster_id`, `probed_at`) only warns |
| 5 No silent drops | Staging's `where <key> is not null` filters have no test that counts what they remove |
| 7 Documentation | Column descriptions are incomplete in staging and intermediate, and in `dbt_importers`. Five descriptions this change didn't touch don't start with the grain: `dim_coffee`, `dim_equipment`, `mart_build_profile`, `int_products`, `int_variant_grams` (`public_price_event` and `public_market_weekly` are their contract's text) |
| 10 Unit tests | None on `release_changes` and most of its steps (`tests/test_dq_rules.py` builds them), `mart_build_profile`, `stg_fetches`, `dim_roaster`, `mart_new_arrivals`, `int_variant_grams_inputs`, `int_importer_inputs` |
