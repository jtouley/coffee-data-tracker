-- Report only (tag report_only): `coffeedata build` builds it after the gate, so it can never hold back a release.
{{ config(tags=['report_only']) }}
-- One row per run the crawl success SLO scores, up to the run being built (int_build_run), numbered from the first.
-- The scheduled weekly runs only. The repo has no one flag for that, so this combines the two
-- definitions it has. The weekly run is dated the Monday of its week: the scheduled crawl jobs run on Mondays and
-- date their run with connectors.week_of. And it set out to fetch every roaster: one of its manifests has mode
-- 'full', the test dec_expected_roasters uses to take a run's expected set from its manifests; a run from before
-- manifests (none at all) is taken as full. So an ad-hoc ingest dated another day (`--run-date` defaults to today:
-- the stored runs of 2026-10-27, 10-28 and 10-30), and a Monday with only sample, --only or retry_failed
-- manifests, have no rows here and spend no budget. A week whose crawl never started has no stored run, so no row
-- and no budget spent either: freshness:served_age_days is what reports a missed week.
select
    s.run_date, s.started_at, s.has_manifest, s.run_date = b.run_date as is_build_run,
    row_number() over (order by s.run_date) as run_no
from {{ ref('int_stored_runs') }} as s
cross join {{ ref('int_build_run') }} as b
where
    s.run_date <= b.run_date
    and isodow(s.run_date) = 1
    and (s.has_full_manifest or not s.has_manifest)
