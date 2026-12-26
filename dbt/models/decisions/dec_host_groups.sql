{%- set key = host_key('c.host') -%}
-- One row per roaster that may share its store with another: the id its resolved host's store goes by.
-- Grouping never reads the crawl status, so a store that is down, reads no coffee for a week, or is parked for a run
-- keeps its aliases: the group changes only when a later successful probe resolves a member to another host (host is
-- the last ok probe's), or by hand (alias_of, opted_out, sources). Every roaster groups whatever its status, except
-- one whose id or host key is a shared host (macro is_shared_host), and one whose store was named by hand (alias_of),
-- which joins that store in dec_roaster_state. A dropped roaster (int_registry_picked) is never here.
-- The canonical id of a group, in order:
--   1. an opted-out one: an opt-out covers the whole store, so its other domains become aliases, never crawled or
--      published;
--   2. a publishable one, so an OSM-only id never hides a publishable store;
--   3. the one whose catalog was read first (first_catalog_run, which only ever moves earlier: history): the id
--      already published keeps the store, so a domain found later, read once or not at all, never takes it over;
--   4. the id equal to the key; 5. one whose first label is the key's (unionroasters.co for unionroasters.com);
--   6. a curated one; 7. the earliest added (null: from the seed alone, so the oldest); 8. the first by name.
select
    c.roaster_id, {{ key }} as host_key,
    first_value(c.roaster_id) over (
        partition by {{ key }}
        order by
            c.opted_out desc, c.is_publishable desc, c.first_catalog_run asc nulls last, c.roaster_id = {{ key }} desc,
            split_part(c.roaster_id, '.', 1) = split_part({{ key }}, '.', 1) desc,
            regexp_matches(coalesce(c.sources, ''), '(^|\+)curated') desc, c.first_added asc nulls first, c.roaster_id
    ) as store_roaster_id
from {{ ref('dec_roaster_crawl') }} as c
where c.alias_of is null
  and not {{ is_shared_host(key, ref('shared_hosts')) }}
  and not {{ is_shared_host(host_key('c.roaster_id'), ref('shared_hosts')) }}
