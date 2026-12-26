-- One row per distinct input of the bag-weight rules (int_snapshots.grams_key) among each coffee's latest record (the
-- rows dim_coffee reads; older weeks' grams are never used, so they aren't recomputed): the product title, its
-- description, tags and URL handle, and each option's title, price as the store states it, and the grams the
-- crawler stored, in the snapshot's order. int_variant_grams runs coffeedata.bag_weight over these.
select distinct on (s.grams_key) s.grams_key, s.title, i.body_text, s.tags, s.handle,
       list_transform(s.variants, lambda v: struct_pack(title := v.title, price := v.price, grams := v.grams))
           as variants
from {{ ref('int_latest_records') }} s
join {{ ref('int_product_inputs') }} i using (input_hash)
