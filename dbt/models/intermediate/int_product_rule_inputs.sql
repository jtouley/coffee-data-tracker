-- Everything a row of int_products is made from, one row per product version (input_hash): its text, Claude's verdict
-- on it when there is one, and the owner's keyword filters, which are the same on every row. int_products keeps the
-- rows whose input here is as it was in the build in use, so a filter that is edited has every version worked out again.
with filters as (
    select
        list(
            struct_pack(phrase := phrase, field := field, applies := applies, baseline := baseline)
            order by filter_key, applies, baseline
        ) as filters
    from {{ ref('stg_prefilter') }}
)
select
    p.input_hash, p.title, p.product_type, p.tags, p.grams, p.body_hash, p.body_text,
    v.label as verdict, v.model as verdict_model, coalesce(f.filters, []) as filters
from {{ ref('int_product_inputs') }} as p
left join {{ ref('stg_verdicts') }} as v on v.input_hash = p.input_hash
cross join filters as f
