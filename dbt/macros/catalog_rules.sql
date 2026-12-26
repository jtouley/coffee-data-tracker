{#- The catalog's three definitions, written once, as columns of dim_coffee; everything else reads the columns. Only
    what has no such column evaluates them again, from this file: release_changes over the served release's
    public_coffee, and the Python readers of a release built before the columns (coffeedata.catalog renders this file
    with jinja2, so plain SQL only: no ref(), var() or other dbt context in here).
    - current: listed now, not the roaster's archived back catalog;
    - retail_current: current, and not wholesale (a roaster's wholesale twin of a retail coffee): what the site, the
      roasters' counts and the volume metrics count;
    - single_origin: retail_current, not a blend, origin known: what the market tables count.
    `alias`: the relation's alias, if the columns need one. -#}
{% macro is_current(alias='') -%}
{%- set a = alias ~ '.' if alias else '' -%}
({{ a }}is_listed and {{ a }}catalog_status <> 'archived')
{%- endmacro %}

{% macro is_retail_current(alias='') -%}
{%- set a = alias ~ '.' if alias else '' -%}
({{ is_current(alias) }} and not {{ a }}is_wholesale)
{%- endmacro %}

{% macro is_single_origin(alias='') -%}
{%- set a = alias ~ '.' if alias else '' -%}
({{ is_retail_current(alias) }} and not {{ a }}is_blend and {{ a }}origin_country is not null)
{%- endmacro %}
