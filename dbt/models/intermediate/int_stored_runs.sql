-- One row per run the lake holds anything of: a manifest (what an ingest set out to fetch, written before it fetches) or a
-- fetch. has_full_manifest: one of its ingests set out to fetch every roaster (mode full).
with stored as (
    select run_date, first_at as started_at, first_at as attempted_at, false as in_manifest, false as full_run
    from {{ ref('int_roaster_runs') }}
    union all by name
    select run_date, started_at, true as in_manifest, full_run from {{ ref('int_run_manifest_roasters') }}
)
select
    run_date, min(started_at) as started_at, min(attempted_at) as first_attempt_at,
    bool_or(in_manifest) as has_manifest, bool_or(full_run) as has_full_manifest
from stored
group by run_date
