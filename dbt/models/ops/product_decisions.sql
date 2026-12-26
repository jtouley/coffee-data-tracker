-- Report only: `coffeedata build` runs it after the gate (tag report_only), so it can never hold back a release.
{{ config(tags=['report_only']) }}
-- Every product a store lists, coffee or not, as of its latest record: whether the build counts it as coffee, what
-- decided (Claude's verdict or the rules), and why (int_products.reason: verdict:<label>, or the rule that decided;
-- decision:include or decision:exclude when the owner's decision overrides them).
-- dim_coffee keeps only the coffees; this is the owner's view of the rest, written beside each release as an ops
-- table (quality.OPS_TABLES, releases/.../build=<id>/ops/) and never served, exported or published.
select
    s.coffee_id, s.roaster_id, s.product_id, s.title, s.product_type, s.url, s.first_record as first_seen,
    s.run_date as last_seen, run.is_current as is_listed, s.input_hash,
    d.is_coffee, p.classified_by, p.verdict_model, v.label as verdict_label,
    case when d.decision is null then p.reason else 'decision:' || d.decision end as reason,
    -- The store's tags (decoded): what a keyword filter on tags matches, for the admin's preview.
    s.tags,
    -- The answer without the owner's keyword filters (Claude's verdict, else the rules), before any decision: what a
    -- product a filter excludes would be if the filter were removed (the admin's removal preview).
    p.unfiltered_is_coffee
from {{ ref('int_latest_records') }} as s
inner join {{ ref('dec_product_versions') }} as d on d.coffee_id = s.coffee_id and d.input_hash = s.input_hash
inner join {{ ref('int_products') }} as p on p.input_hash = s.input_hash
inner join {{ ref('int_runs') }} as run on run.roaster_id = s.roaster_id and run.run_date = s.run_date
left join {{ ref('stg_verdicts') }} as v on v.input_hash = s.input_hash
