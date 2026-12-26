-- One row per product version (input_hash) of int_fetch_product_inputs, with what the crawl's coffee rule reads: each
-- is classified once, however many fetches list it (int_crawl_rule_coffees).
select i.input_hash, i.title, i.product_type, i.tags, i.grams, i.body_hash, b.body_text
from {{ ref('int_fetch_product_inputs') }} as i
left join {{ ref('stg_bodies') }} as b on b.body_hash = i.body_hash
qualify row_number() over (partition by i.input_hash order by i.roaster_id, i.batch_id, i.product_id) = 1
