-- One row per coffee in the catalog: what dim_coffee holds, and what every mart, price event and public table can
-- point at. Two things decide it.
-- The latest record counts as coffee (dec_product_versions): a product the classifier or the owner no longer considers
-- coffee drops out entirely, with its history.
-- Its roaster_id is its store's own: an alias's coffees (dec_roaster_state: another roaster_id serves the same store)
-- are the canonical id's own products, so one store's coffees are counted once.
select l.coffee_id, l.roaster_id
from {{ ref('int_latest_records') }} as l
inner join {{ ref('dec_product_versions') }} as d on d.coffee_id = l.coffee_id and d.input_hash = l.input_hash
where d.is_coffee
    and not exists (
        select 1 from {{ ref('dec_roaster_state') }} as a
        where a.roaster_id = l.roaster_id and a.roaster_id <> a.canonical_roaster_id
    )
