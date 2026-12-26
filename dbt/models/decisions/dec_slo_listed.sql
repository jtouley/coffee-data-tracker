-- Report only (tag report_only): `coffeedata build` builds it after the gate, so it can never hold back a release.
{{ config(tags=['report_only']) }}
-- One row per scored run (dec_slo_runs) and roaster it set out to fetch: its full manifests' roasters; for a run from
-- before manifests, the ones it tried. How the run left each: outcome is the crawl's word for the fetch, ok the only
-- success. platform: its connector as the run recorded it, by its latest attempt, else its manifest.
with listed as (
    select r.run_date, m.roaster_id, m.status, m.adapter
    from {{ ref('dec_slo_runs') }} as r
    inner join {{ ref('int_run_manifest_roasters') }} as m on m.run_date = r.run_date
    where m.full_run
    union all by name
    select r.run_date, t.roaster_id, cast(null as varchar) as status, cast(null as varchar) as adapter
    from {{ ref('dec_slo_runs') }} as r
    inner join {{ ref('int_roaster_runs') }} as t on t.run_date = r.run_date
    where not r.has_manifest
)
select
    l.run_date, l.roaster_id, l.status, coalesce(t.adapter, l.adapter) as platform,
    case
        when t.ok then 'ok'
        when t.unavailable then 'unavailable'
        when t.quarantined then 'quarantined'
        when t.challenge is not null then 'challenged'
        when t.roaster_id is not null then 'failed'
        else 'not_attempted'
    end as outcome
from listed as l
left join {{ ref('int_roaster_runs') }} as t on t.run_date = l.run_date and t.roaster_id = l.roaster_id
