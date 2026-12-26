-- Current roaster state: dec_roaster_crawl, with each roaster's store (canonical_roaster_id). One store, one
-- roaster_id: the ids whose resolved hosts are one (dec_host_groups), and a roaster whose alias_of names another, by
-- hand, joins that one's store (an alias_of target that is itself an alias of its host group never makes a chain).
-- registry.STATE_SQL decides the same for the crawl (tests/test_dbt.py checks the two agree on every roaster).
-- Upstream of dim_coffee (which leaves aliases out), so it reads no coffee table: dim_roaster adds the coffee counts.
select
    c.roaster_id, c.roaster_name, c.city, c.state, c.country, c.locations, c.is_chain, c.opted_out, c.sources,
    c.is_publishable, c.alias_of, c.first_added, c.first_catalog_run, c.host, c.platform, c.last_probed, c.last_ok_run,
    c.last_fetch, c.crawl_status,
    coalesce(t.store_roaster_id, c.alias_of, g.store_roaster_id, c.roaster_id) as canonical_roaster_id,
    -- alias: another roaster_id serves the same store. Never crawled, never in dim_coffee or the public tables. An
    -- opted-out id keeps opted_out.
    case
        when c.crawl_status <> 'opted_out' and canonical_roaster_id <> c.roaster_id then 'alias'
        else c.crawl_status
    end as status
from {{ ref('dec_roaster_crawl') }} as c
left join {{ ref('dec_host_groups') }} as g on g.roaster_id = c.roaster_id
left join {{ ref('dec_host_groups') }} as t on t.roaster_id = c.alias_of
