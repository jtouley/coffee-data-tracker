{%- set chain_flags = var('chain_flags', none) -%}
-- One row per roaster someone decided is a chain, or isn't, over its store count: the build's snapshot's chain flags
-- (var chain_flags, the admin's Sources page, which `coffeedata build` passes once a published snapshot carries
-- them), else config/seeds/chain_overrides.csv.
{%- if chain_flags is none %}
select roaster_id, is_chain from {{ ref('chain_overrides') }}
{%- else %}
select cast(null as varchar) as roaster_id, cast(null as boolean) as is_chain
where false
{%- for f in chain_flags %}
{#- `chain` is a JSON boolean (decisions.check): rendered as true or false, and cast, so anything else fails #}
union all by name
select
    '{{ f.roaster_id | replace("'", "''") }}' as roaster_id,
    cast('{{ f.chain | string | lower }}' as boolean) as is_chain
{%- endfor %}
{%- endif %}
