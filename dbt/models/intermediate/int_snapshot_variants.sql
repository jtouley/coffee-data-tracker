-- One row per bag (variant) of each product's record in int_snapshots: the one place the nested variants are taken
-- apart. The catalog's prices read the latest record's bags, and the price events every run's.
select
    s.coffee_id, s.run_date, t.position, s.roaster_id, s.fetched_at, s.input_hash, t.v.variant_id, t.v.title,
    t.v.price_usd, t.v.grams, t.v.available, t.v.currency, t.v.is_usd
from {{ ref('int_snapshots') }} as s
cross join unnest(s.variants) with ordinality as t (v, position)
