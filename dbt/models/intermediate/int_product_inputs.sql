-- One row per product version (int_product_versions) with its description's text. int_products runs the current
-- classifier and rules over these (int_product_rule_inputs adds the rest it reads).
select v.input_hash, v.title, v.product_type, v.tags, v.body_hash, v.grams, b.body_text
from {{ ref('int_product_versions') }} as v
left join {{ ref('stg_bodies') }} as b on b.body_hash = v.body_hash
