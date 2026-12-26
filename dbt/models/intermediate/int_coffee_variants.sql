-- One row per bag of each product's latest record, with the bag-weight rules' grams (int_variant_grams, by position):
-- the crawler's reading of the option's title, corrected where it misread it, and filled from the product title or
-- description where the options state no weight (coffeedata.bag_weight; eval/bag_grams). A product whose version has
-- no row there keeps its stored grams (variant_grams_are_valid fails the build first).
select
    v.coffee_id, v.position, v.variant_id, v.available, v.price_usd,
    case when g.grams is null then v.grams else g.grams[v.position] end as grams, p.is_wholesale
from {{ ref('int_latest_records') }} as l
inner join {{ ref('int_snapshot_variants') }} as v on v.coffee_id = l.coffee_id and v.run_date = l.run_date
inner join {{ ref('int_products') }} as p on p.input_hash = l.input_hash
left join {{ ref('int_variant_grams') }} as g on g.grams_key = l.grams_key
