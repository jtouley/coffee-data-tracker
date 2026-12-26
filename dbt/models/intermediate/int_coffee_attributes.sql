{%- set origin = 'case when e.roaster_id is null then p.origin_country else e.origin_country end' -%}
{%- set attributes = ['origin_region', 'producer', 'process', 'varietals', 'elevation_masl_min', 'elevation_masl_max',
                      'roast_level', 'tasting_notes'] -%}
-- One row per product (coffee_id), as of its latest record: what its text says of it. Claude's extraction of the
-- description, where there is one (int_llm_enrichments), replaces every attribute the rules read (int_products), a
-- null included.
select
    l.coffee_id, p.clean_title as title, p.is_wholesale, p.classified_by, p.verdict_model,
    -- the origin as the text spells it (int_coffee_origins maps it to a country); a blank one counts as none
    case when trim({{ origin }}) <> '' then {{ origin }} end as origin_country_raw,
    {%- for a in attributes %}
    case when e.roaster_id is null then p.{{ a }} else e.{{ a }} end as {{ a }},
    {%- endfor %}
    coalesce(case when e.roaster_id is null then p.is_blend else e.is_blend end, false) as is_blend,
    coalesce(case when e.roaster_id is null then p.is_decaf else e.is_decaf end, false) as is_decaf,
    case when e.roaster_id is null then 'rules' else 'llm' end as enrichment_method,
    -- false, not null, for one the owner included that the rules call not coffee: they extracted nothing
    coalesce(not p.needs_llm, false) as rules_complete
from {{ ref('int_latest_records') }} as l
inner join {{ ref('int_products') }} as p on p.input_hash = l.input_hash
left join {{ ref('int_llm_enrichments') }} as e
    on e.roaster_id = l.roaster_id and e.product_id = l.product_id and e.body_hash = l.body_hash
