-- One row per roaster, product and version in the lake whose tags change when decoded, with both forms: the raw tags,
-- which the Python readers of the lake (registry.py, enrich.py, verdict.py) see, and the decoded tags, which the build
-- sees (int_snapshots, int_fetch_product_inputs). int_tag_decoding_parity runs the rules over both.
-- The tags are decoded before the row is picked: a window keeps every column it is given for every row, and
-- int_tag_map's one value holds thousands of tags.
with decoded as (
    select
        s.roaster_id, s.product_id, {{ product_input_hash('s') }} as input_hash, s.title, s.product_type,
        s.tags as raw_tags, {{ decode_tags_with('s.tags', 'm.tag_map') }} as tags, s.body_hash,
        list_transform(s.variants, lambda v: v.grams) as grams, s.run_date, s.batch_id
    from {{ ref('base_snapshots') }} as s
    cross join {{ ref('int_tag_map') }} as m
)

select roaster_id, product_id, input_hash, title, product_type, raw_tags, tags, body_hash, grams
from decoded
where tags is distinct from raw_tags
-- everything the version's key is made from is the same in each of its records
qualify row_number() over (partition by roaster_id, product_id, input_hash order by run_date, batch_id) = 1
