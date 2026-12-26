-- One row per origin spelling the lake holds, as captured: the rules' in int_products, Claude's in stg_enrichments.
-- spelling_key is how it is looked up in the origin_country_iso seed: trimmed, in lower case.
with captured as (
    select origin_country as raw_value from {{ ref('int_products') }}
    union all by name
    select origin_country as raw_value from {{ ref('stg_enrichments') }} where method = 'llm'
)
select raw_value, lower(trim(raw_value)) as spelling_key
from captured
where trim(raw_value) <> ''
group by raw_value
