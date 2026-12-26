-- One row per roaster the build's run (int_build_run) should have fetched. That is what the run's ingests recorded,
-- before fetching, that they set out to fetch (their manifests), plus any roaster the run actually tried. A run with no
-- full manifest (one from before manifests, or only --sample, --only or --retry-failed ingests) has its set
-- reconstructed: every roaster that is ingestable now (pending, active, no_coffee, no_catalog) and was known before the
-- run started, plus those two. Any other manifest only adds to the set, never shrinks it, so a partial ingest can't
-- make a run look complete.
with known as (
    select b.run_date, m.roaster_id
    from {{ ref('int_build_run') }} as b
    inner join {{ ref('int_run_manifest_roasters') }} as m on m.run_date = b.run_date
    union all by name
    select b.run_date, t.roaster_id
    from {{ ref('int_build_run') }} as b
    inner join {{ ref('int_roaster_runs') }} as t on t.run_date = b.run_date
    union all by name
    select b.run_date, s.roaster_id
    from {{ ref('dec_roaster_state') }} as s
    cross join {{ ref('int_build_run') }} as b
    left join {{ ref('int_stored_runs') }} as r on r.run_date = b.run_date
    left join {{ ref('int_registry') }} as g on g.roaster_id = s.roaster_id
    where
        s.status in ('pending', 'active', 'no_coffee', 'no_catalog')
        and r.has_full_manifest is not true
        and (g.first_added is null or r.first_attempt_at is null or g.first_added < r.first_attempt_at)
)
select
    k.run_date, k.roaster_id,
    case when bool_or(r.has_full_manifest) then 'manifest' else 'reconstructed' end as expected_from
from known as k
left join {{ ref('int_stored_runs') }} as r on r.run_date = k.run_date
group by k.run_date, k.roaster_id
