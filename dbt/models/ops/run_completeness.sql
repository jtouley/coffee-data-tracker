-- Did this week's run try every roaster it should have? One row per roaster expected in the run (dec_expected_roasters:
-- what the run's manifests list, or that set reconstructed). Ingestion is append-only, so a skipped roaster leaves no
-- trace except its absence; this is where that absence becomes visible. A failed fetch counts as attempted.
--
-- has_catalog and catalog_ok are what run_ok_rate and adapter_ok_rate count. A roaster known to have no catalog
-- (no_catalog: its fetches succeed with 0 products) says nothing about whether the run worked, so it is left out:
-- has_catalog is false when this run's fetch succeeded with 0 products, or failed after only empty successes,
-- and no fetch up to this run ever returned a product. A roaster never fetched successfully is unknown, and counts
-- (a failure there counts against the run). catalog_ok: this run fetched it and got products, so an adapter that
-- "succeeds" with nothing doesn't count as working for a roaster that has a catalog. adapter: this run's latest
-- attempt's, else its latest earlier one's, else the one its platform maps to (models.Roaster.adapter). partial
-- and challenge are this run's (int_roaster_runs), for the fetch-health check: a partial ok fetch counts as ok here
-- when it has products, and a challenged one as a failure.
with earlier as (
    -- what the runs before this one showed of each roaster
    select
        r.roaster_id, arg_max(r.adapter, (r.run_date, r.adapter)) as adapter, bool_or(r.ok) as any_ok,
        bool_or(r.catalog_ok) as any_products
    from {{ ref('int_roaster_runs') }} as r
    inner join {{ ref('int_build_run') }} as b on r.run_date < b.run_date
    group by r.roaster_id
)
select
    e.run_date, e.roaster_id, t.roaster_id is not null as attempted, coalesce(t.ok, false) as ok, e.expected_from,
    coalesce(t.adapter, p.adapter, case
        when d.platform in ('shopify', 'woocommerce') then d.platform
        when rtrim(d.platform, '?') in ('squarespace', 'square_online') then rtrim(d.platform, '?')
        else 'generic'
    end) as adapter,
    case
        when t.unavailable then false  -- a closed store says nothing about whether the run worked
        when t.quarantined then false  -- nor does one store that crashed the crawler
        when p.any_products or t.products > 0 then true
        when t.ok then t.products is null  -- succeeded with 0 products (null: an older file)
        else p.any_ok is not true  -- failed, or not tried, after only empty successes; or unknown
    end as has_catalog,
    coalesce(t.catalog_ok, false) as catalog_ok,
    coalesce(t.unavailable, false) as unavailable,
    coalesce(t.quarantined, false) as quarantined,
    coalesce(t.partial, false) as partial,
    t.partial_reason,
    t.challenge
from {{ ref('dec_expected_roasters') }} as e
left join {{ ref('int_roaster_runs') }} as t on t.roaster_id = e.roaster_id and t.run_date = e.run_date
left join earlier as p on p.roaster_id = e.roaster_id
left join {{ ref('dec_roaster_state') }} as d on d.roaster_id = e.roaster_id
