-- One row per product version (input_hash) of int_escaped_tag_inputs, with both forms of its tags and what the rules
-- read beside them: int_tag_decisions compares each once.
with versions as (
    -- input_hash is made from every other column, so the rows of one version are alike
    select distinct input_hash, title, product_type, raw_tags, tags, body_hash, grams
    from {{ ref('int_escaped_tag_inputs') }}
)
select v.input_hash, v.title, v.product_type, v.raw_tags, v.tags, v.body_hash, v.grams, b.body_text
from versions as v
left join {{ ref('stg_bodies') }} as b on b.body_hash = v.body_hash
