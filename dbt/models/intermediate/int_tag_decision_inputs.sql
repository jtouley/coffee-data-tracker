-- One row per product version (input_hash) of int_escaped_tag_inputs, with both forms of its tags and what the rules
-- read beside them: int_tag_decisions compares each once.
select i.input_hash, i.title, i.product_type, i.raw_tags, i.tags, i.body_hash, i.grams, b.body_text
from {{ ref('int_escaped_tag_inputs') }} as i
left join {{ ref('stg_bodies') }} as b on b.body_hash = i.body_hash
qualify row_number() over (partition by i.input_hash order by i.roaster_id, i.product_id) = 1
