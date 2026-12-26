-- One row per origin spelling the lake holds, as captured, resolved to ISO 3166-1 by the origin_country_iso seed.
-- The captured values stay as they are; dim_coffee publishes the ISO short name and alpha-2 code from here. The seed's
-- reading of the whole spelling, if it has one: a country, not_a_country (a continent or a region larger than a
-- country) or ambiguous (a place more than one country shares: New Guinea), only a country with codes. Else the
-- reading as a list (int_origin_lists). Anything else is unmapped: no code, never a guess.
-- origin_countries_are_mapped warns on an unmapped spelling in dim_coffee, and triage opens an issue for it.
--
-- display_name: what the site shows (var origin_names): the ISO short name, or with `common` the origin_display_name
-- seed's name where it has one.
{%- set names = var('origin_names') %}
{%- if names not in ['iso', 'common'] %}
{{ exceptions.raise_compiler_error("var origin_names must be iso or common, not " ~ names) }}
{%- endif %}
select
    s.raw_value,
    coalesce(i.kind, l.list_kind, 'unmapped') as kind,
    coalesce(i.alpha2, l.alpha2) as alpha2,
    coalesce(i.alpha3, l.alpha3) as alpha3,
    coalesce(i.iso_short_name, l.iso_short_name) as iso_short_name,
    coalesce(i.region, l.region) as region,
    {% if names == 'common' -%}
    coalesce(d.display_name, i.iso_short_name, l.iso_short_name) as display_name
    {%- else -%}
    coalesce(i.iso_short_name, l.iso_short_name) as display_name
    {%- endif %}
from {{ ref('int_origin_spellings') }} as s
left join {{ ref('origin_country_iso') }} as i on lower(trim(i.raw_value)) = s.spelling_key
left join {{ ref('int_origin_lists') }} as l on l.raw_value = s.raw_value
left join {{ ref('origin_display_name') }} as d on d.alpha2 = coalesce(i.alpha2, l.alpha2)
