-- Report only: `coffeedata build` runs it after the gate (tag report_only), so it never holds back a release. The
-- admin's Release page reads it from the draft build's ops tables (eval/prefilter/README.md).
{{ config(tags=['report_only']) }}
-- What a keyword filter change does to today's catalog, product by product: a census, not a sample.
--   excluded: a listed product this build's filters newly exclude (int_products.prefilter_new): no rule of the code
--     excluded it and no filter of the served build did.
--   restored: a listed product a filter of the served build excluded and none of this build's does
--     (int_products.prefilter_restored): it goes back to Claude and the rules.
-- Left out: products no store lists any more (is_listed false), and those an owner's decision settles (an include
-- keeps a product, an exclude already removed it).
-- claude: Claude's stored call on the version: coffee, not_coffee, or no_verdict (none yet, or unsure). An excluded
-- product Claude calls coffee or has no verdict on is one the owner reviews before an over-50 Publish.
-- is_coffee_after: the build's answer with this change (a restored product comes back to the catalog when true).
select
    case when p.prefilter_new then 'excluded' else 'restored' end as direction,
    d.coffee_id, d.roaster_id, d.title, d.url, d.input_hash,
    case when p.prefilter_new then p.prefilter else p.baseline_prefilter end as prefilter,
    d.verdict_label,
    case when d.verdict_label in ('coffee', 'not_coffee') then d.verdict_label else 'no_verdict' end as claude,
    d.is_coffee as is_coffee_after
from {{ ref('product_decisions') }} as d
inner join {{ ref('int_products') }} as p on p.input_hash = d.input_hash
where (p.prefilter_new or p.prefilter_restored) and d.is_listed and d.reason not like 'decision:%'
