-- One row per product and counted run of its roaster (int_runs): the product as the store listed it, with its key
-- (coffee_id), its options and tags cleaned, and the hash of what each set of rules reads.
-- payload_hash is fetch metadata for the lake (real changes, repeated fetches), not part of any mart.
-- Tags are decoded here (some stores' APIs return them HTML-escaped: "Parts &amp; Equipment"); the lake keeps the
-- raw value, and input_hash stays over it, so stored verdicts and enrichments still join. Each distinct escaped tag
-- is decoded once (int_escaped_tags).
select
    s.roaster_id || ':' || s.product_id as coffee_id, s.run_date, s.roaster_id, s.product_id, s.handle, s.url,
    s.title, s.platform, s.vendor, s.product_type, {{ decode_tags_with('s.tags', 'm.tag_map') }} as tags, s.image,
    s.body_hash, {{ cleaned_variants('s.variants', 'g.country') }} as variants, s.published_at, r.fetched_at,
    -- Everything the classifier and the extraction rules read. int_products runs them once per distinct value.
    {{ product_input_hash('s') }} as input_hash,
    -- Everything the bag-weight rules read (coffeedata.bag_weight). int_variant_grams runs them once per value.
    {{ variant_grams_key('s') }} as grams_key
from {{ ref('base_snapshots') }} as s
inner join {{ ref('int_runs') }} as r
    on r.roaster_id = s.roaster_id and r.run_date = s.run_date and r.batch_id = s.batch_id
left join {{ ref('int_registry') }} as g on g.roaster_id = s.roaster_id
cross join {{ ref('int_tag_map') }} as m
