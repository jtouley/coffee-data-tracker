{#- The product-version key over a snapshots row: everything the classifier and the extraction rules read
    (int_products runs them once per value). Same expression as coffeedata.products.INPUT_HASH_SQL. -#}
{% macro product_input_hash(s) -%}
md5(to_json(struct_pack({{ s }}.title, {{ s }}.product_type, {{ s }}.tags, {{ s }}.body_hash,
                        grams := list_transform({{ s }}.variants, lambda v: v.grams))))
{%- endmacro %}

{#- A product's options as the marts read them, over a snapshots row's variants and its roaster's country:
    - variant_id: older generic-adapter snapshots can repeat one within a product (stores that reuse a SKU across
      offers); a repeat gets the '<id>#<index>' suffix the adapter now writes, so the ids are unique;
    - price_usd, is_usd, price: the lake keeps each price as the store states it, with its currency (raw 1.6.0; null
      in older files and where a store states none). is_usd (macro is_usd): the store states USD, or states no
      currency and the roaster is in the US. Only then is there a price_usd; `price` keeps the store's own. A stated
      non-USD currency, or none from a roaster outside the US (or not in the registry), is never published as dollars;
    - available: an option whose availability the store doesn't state is available. -#}
{% macro cleaned_variants(variants, country) -%}
list_transform({{ variants }}, lambda v, i: struct_update(v,
        variant_id := case
            when list_contains(list_transform({{ variants }}[:i - 1], lambda w: w.variant_id), v.variant_id)
                then v.variant_id || '#' || (i - 1)
            else v.variant_id end,
        price := v.price_usd,
        is_usd := {{ is_usd('v.currency', country) }},
        price_usd := case when {{ is_usd('v.currency', country) }} then v.price_usd end,
        available := coalesce(v.available, true)))
{%- endmacro %}

{#- What coffeedata.bag_weight reads to give each variant its grams, over a snapshots row: the product title, the
    description, the tags, the URL handle, and each option's title, price and stored grams (int_variant_grams runs
    it once per value). -#}
{% macro variant_grams_key(s) -%}
md5(to_json(struct_pack({{ s }}.title, {{ s }}.body_hash, {{ s }}.tags, {{ s }}.handle,
                        options := list_transform({{ s }}.variants,
                            lambda v: struct_pack(title := v.title, price := v.price_usd, grams := v.grams)))))
{%- endmacro %}
