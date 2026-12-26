-- Coffees per ok fetch, counted as the crawl counted them before ELT: the rules alone (int_crawl_rule_coffees: no
-- stored verdicts, not the build's listed count, no suspect-run filter). Only for fetches whose crawl recorded no
-- count (int_fetch_product_inputs); dim_roaster reads `coalesce(stg_fetches.coffees, this)`, so a roaster's status is
-- decided as it was before ELT. registry.connect_for_state counts the same way for the crawl's own selection.
select i.roaster_id, i.batch_id, count(*) filter (where c.is_coffee) as coffees
from {{ ref('int_fetch_product_inputs') }} as i
inner join {{ ref('int_crawl_rule_coffees') }} as c on c.input_hash = i.input_hash
group by i.roaster_id, i.batch_id
