{%- set decoded = decode_tags_with('s.tags', 'm.tag_map') -%}
-- One row per roaster, product and version in the lake whose tags change when decoded, with both forms: the raw tags,
-- which the Python readers of the lake (registry.py, enrich.py, verdict.py) see, and the decoded tags, which the build
-- sees (int_snapshots, int_fetch_product_inputs). int_tag_decoding_parity runs the rules over both.
select
    s.roaster_id, s.product_id, {{ product_input_hash('s') }} as input_hash, s.title, s.product_type,
    s.tags as raw_tags, {{ decoded }} as tags, s.body_hash,
    list_transform(s.variants, lambda v: v.grams) as grams
from {{ ref('base_snapshots') }} as s
cross join {{ ref('int_tag_map') }} as m
where {{ decoded }} is distinct from s.tags
-- everything the version's key is made from is the same in each of its records
qualify row_number() over (
        partition by s.roaster_id, s.product_id, {{ product_input_hash('s') }} order by s.run_date, s.batch_id
    ) = 1
