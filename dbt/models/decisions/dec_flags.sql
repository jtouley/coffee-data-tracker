{%- set rules = var('rules')['rules'] %}
{%- set flags = {
    'verdict_flip': ref('flag_verdict_flip'),
    'shared_body': ref('flag_shared_body'),
    'non_coffee_type': ref('flag_non_coffee_type'),
} %}
-- One row per flag of this build (rule x product): every rule's (flag_<id>, one per rule type in coffeedata.rules),
-- with the rule's family and what the flag says about the product, from the settings (var rules).
{%- for id, r in rules.items() %}
select
    '{{ id }}' as rule, '{{ r['family'] }}' as family,
    case direction
        {%- for d, pol in r['polarity'].items() %}
        when '{{ d }}' then '{{ pol }}'
        {%- endfor %}
    end as polarity,
    direction, coffee_id, roaster_id, evidence, evidence_key
from {{ flags[id] }}
{{ 'union all by name' if not loop.last }}
{%- endfor %}
{%- if not rules %}
select
    cast(null as varchar) as rule, cast(null as varchar) as family, cast(null as varchar) as polarity,
    cast(null as varchar) as direction, cast(null as varchar) as coffee_id, cast(null as varchar) as roaster_id,
    cast(null as varchar) as evidence, cast(null as varchar) as evidence_key
where false
{%- endif %}
