-- Report only (tag report_only): `coffeedata build` builds it after the gate, so it can never hold back a release.
{{ config(tags=['report_only']) }}
-- The crawl success SLO's population (#96, docs/TRIAGE.md "The crawl success SLO"): one row per scored run and
-- roaster known in it, whether it counts, and how the run left it. The owner's definition (2026-11-02): the
-- denominator is every roaster the run is expected to fetch, not opted out, with a platform, across every
-- connector; unreachable and no-catalog roasters count against it.
--
-- Everything is read from what the runs themselves stored (their manifests and their fetches), up to the run being
-- built (as_of_run, else the latest stored): no clock, no earlier build, and no roaster state from after the run.
-- So the same raw builds the same rows, and a run built again later has the rows it had. Two exceptions, on rows
-- the run didn't list (below).
--
-- Scored runs: the scheduled weekly runs only (dec_slo_runs).
-- Known in a run: every roaster the run listed in a full manifest (the crawl's pool when it started: the roasters
-- with a platform, not opted out and not an alias), or, for a run from before manifests, tried; plus every roaster
-- an earlier scored run listed that this one didn't (expected_by_run false). Those are the roasters the crawl has
-- stopped trying (unreachable after max_failures failed runs): they count as not fetched, so giving up on a store
-- never raises the share. A partial pull (an --only, "Pull now", sample or retry_failed manifest, or an ad-hoc run)
-- never makes a roaster known: a roaster only such a pull touched has no row in that run or any later one. Nor
-- does the registry alone: a roaster no scored run has listed has no row, and one removed from the registry (no
-- dec_roaster_state row now) has no row in the runs that didn't list it. That removal, like an alias, is read as
-- it is now (raw has no date for it).
--
-- counted is false, with excluded_reason, only for a roaster the run didn't list:
--   opted_out  it had opted out before the run started (int_registry.opted_out_at; an opt-out stated in the seed
--              list has no date and counts from the start);
--   alias      another roaster_id serves the same store, which is counted once, as itself. The one attribute read
--              as it is now, not as it was at the run: raw records no date for it.
-- A roaster the run listed or tried counts, whatever became of it later. Everything else counts too: chains
-- (crawled, only left out of the public tables), no-catalog and no-coffee stores, stores found closed in the run,
-- quarantined, challenged, parked or blocked ones, and those not tried at all.
--
-- ok is the run's int_roaster_runs.ok, as run_completeness.ok: an attempt in the run was ok, so a retry that fixed
-- a failure counts, a partial read counts, and so does an ok fetch of a store with no products. outcome says why
-- not. platform is the connector as the runs recorded it: the run's latest attempt's adapter, else its manifest's,
-- else the latest earlier run's. status is the roaster's when the run's manifest listed it.
with first_listed as (
    select roaster_id, min(run_date) as run_date from {{ ref('dec_slo_listed') }} group by roaster_id
),
connectors as (
    select run_date, roaster_id, platform from {{ ref('dec_slo_listed') }} where platform is not null
)
select
    r.run_date, f.roaster_id, coalesce(l.platform, p.platform, 'unknown') as platform, l.status,
    case
        when l.roaster_id is not null then null
        when s.opted_out and (g.opted_out_at is null or g.opted_out_at < r.started_at) then 'opted_out'
        when s.status = 'alias' then 'alias'
    end as excluded_reason,
    excluded_reason is null as counted,
    l.roaster_id is not null as expected_by_run,
    coalesce(l.outcome <> 'not_attempted', false) as attempted,
    coalesce(l.outcome = 'ok', false) as ok,
    coalesce(l.outcome, 'not_attempted') as outcome,
    r.is_build_run
from {{ ref('dec_slo_runs') }} as r
inner join first_listed as f on f.run_date <= r.run_date
left join {{ ref('dec_slo_listed') }} as l on l.run_date = r.run_date and l.roaster_id = f.roaster_id
asof left join connectors as p on p.roaster_id = f.roaster_id and p.run_date < r.run_date
left join {{ ref('dec_roaster_state') }} as s on s.roaster_id = f.roaster_id
left join {{ ref('int_registry') }} as g on g.roaster_id = f.roaster_id
where l.roaster_id is not null or s.roaster_id is not null
