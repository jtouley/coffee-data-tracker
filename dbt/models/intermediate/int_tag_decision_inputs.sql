-- The distinct product versions (input_hash) of int_escaped_tag_inputs, with both forms of their tags and what the
-- rules read beside them: int_tag_decisions compares each once.
select distinct on (input_hash)
       input_hash, title, product_type, raw_tags, tags, body_hash, grams, body_text
from {{ ref('int_escaped_tag_inputs') }}
