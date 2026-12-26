-- One row per product version (input_hash) of int_snapshots: the title, type, tags, bag sizes and description that
-- the classifier and the extraction rules read, which every record of the version shares.
select input_hash, title, product_type, tags, body_hash, list_transform(variants, lambda v: v.grams) as grams
from {{ ref('int_snapshots') }}
qualify row_number() over (partition by input_hash order by coffee_id, run_date) = 1
