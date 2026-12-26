-- One row per roaster of the registry: whether it is a chain, and its crawl status from history alone, before one
-- store's ids are made one (dec_roaster_state).
select
    r.roaster_id, r.roaster_name, r.city, r.state, r.country, r.locations,
    -- A chain: more than chain_store_threshold stores (locations), unless an override (dec_chain_overrides) says
    -- otherwise. Still crawled and kept in the internal marts; public_roaster leaves it out of every public output.
    coalesce(o.is_chain, r.locations > {{ var('chain_store_threshold') }}) as is_chain,
    r.opted_out, r.sources, r.is_publishable, r.alias_of, r.first_added, h.first_catalog_run, s.host, s.host_key,
    s.id_key, s.platform,
    s.last_probed, f.run_date as last_ok_run, h.last_fetch,
    case
        when r.opted_out then 'opted_out'
        when h.recent_runs >= {{ var('max_failures') }} and h.recent_failures = h.recent_runs
            and (s.probed_at is null or s.probed_at < h.last_fetch or s.probe_status <> 'ok') then 'unreachable'
        when s.platform is null or s.platform like 'http\_%' escape '\' then 'unreachable'
        when f.roaster_id is null then 'pending'
        when f.coffees > 0 then 'active'
        when f.products > 0 then 'no_coffee'
        else 'no_catalog'
    end as crawl_status
from {{ ref('int_registry') }} as r
inner join {{ ref('int_roaster_sites') }} as s on s.roaster_id = r.roaster_id
left join {{ ref('dec_chain_overrides') }} as o on o.roaster_id = r.roaster_id
left join {{ ref('int_roaster_fetch_history') }} as h on h.roaster_id = r.roaster_id
left join {{ ref('int_last_ok_fetch') }} as f on f.roaster_id = r.roaster_id
