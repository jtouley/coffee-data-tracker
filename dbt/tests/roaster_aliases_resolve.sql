-- Error: every alias points at a roaster that is its own canonical id, and never hides a store the public tables
-- may list. A row is
--   * an alias whose canonical id is itself an alias (a chain): the store would have no id the crawl reads (an id
--     the registry doesn't have is dim_roaster.canonical_roaster_id's foreign key, in the contract);
--   * a publishable alias (dim_roaster.is_publishable) whose canonical id is neither publishable nor opted out: the store
--     would be crawled under an id the public tables can't list, so it would leave them. The host rule never does
--     this (it ranks publishable ids first); a hand-set alias_of can.
-- The crawl status is not checked: a canonical id that is down or reads no coffee for a while keeps its store
-- (dec_host_groups), and this error test must not fail a release for an outage.
select a.roaster_id, a.canonical_roaster_id, c.canonical_roaster_id as target_canonical, c.status as target_status,
       c.sources as target_sources, c.country as target_country
from {{ ref('dim_roaster') }} a
join {{ ref('dim_roaster') }} c on c.roaster_id = a.canonical_roaster_id
where a.roaster_id <> a.canonical_roaster_id
  and (c.canonical_roaster_id <> c.roaster_id
       or (a.is_publishable and not c.opted_out and not c.is_publishable))
