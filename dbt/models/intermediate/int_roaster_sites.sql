-- One row per roaster of the registry: where its store is and what runs it, as its last ok probe found it, else as the
-- seed list recorded it. A failed probe never erases a host or a platform already known; only the fetch history
-- decides that a store is out of reach (dec_roaster_crawl).
select
    r.roaster_id, coalesce(g.final_host, r.seed_host, r.roaster_id) as host,
    -- one store's key, from its host and from the id (macro host_key: dec_host_groups)
    {{ host_key('host') }} as host_key, {{ host_key('r.roaster_id') }} as id_key,
    coalesce(g.platform, r.seed_platform) as platform,
    coalesce(cast(p.probed_at as date), r.seed_probed) as last_probed, p.probed_at, p.status as probe_status
from {{ ref('int_registry') }} as r
left join {{ ref('int_last_probe') }} as p on p.roaster_id = r.roaster_id
left join {{ ref('int_last_good_probe') }} as g on g.roaster_id = r.roaster_id
