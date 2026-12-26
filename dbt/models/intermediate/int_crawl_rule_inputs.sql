-- One row per product version (input_hash) of int_fetch_product_inputs, with what the crawl's coffee rule reads: each
-- is classified once, however many fetches list it (int_crawl_rule_coffees).
with versions as (
    -- input_hash is made from every other column, so the rows of one version are alike
    select distinct input_hash, title, product_type, tags, grams, body_hash
    from {{ ref('int_fetch_product_inputs') }}
)
select v.input_hash, v.title, v.product_type, v.tags, v.grams, v.body_hash, b.body_text
from versions as v
left join {{ ref('stg_bodies') }} as b on b.body_hash = v.body_hash
