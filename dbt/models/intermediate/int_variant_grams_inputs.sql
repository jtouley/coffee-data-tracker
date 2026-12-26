-- One row per distinct input of the bag-weight rules (int_snapshots.grams_key) among each coffee's latest record (the
-- rows dim_coffee reads; older weeks' grams are never used, so they aren't recomputed): the product title, its
-- description, tags and URL handle, and each option's title, price as the store states it, and the grams the
-- crawler stored, in the snapshot's order. int_variant_grams runs coffeedata.bag_weight over these.
select
    s.grams_key, s.title, b.body_text, s.tags, s.handle,
    list_transform(s.variants, lambda v: struct_pack(title := v.title, price := v.price, grams := v.grams)) as variants
from {{ ref('int_latest_records') }} as s
left join {{ ref('stg_bodies') }} as b on b.body_hash = s.body_hash
qualify row_number() over (partition by s.grams_key order by s.coffee_id, s.input_hash) = 1
