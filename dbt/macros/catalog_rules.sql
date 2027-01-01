{#- The catalog's three definitions, written once, as columns of dim_coffee; everything else reads the columns. Only
    what has no such column evaluates them again, from this file: release_changes over the served release's
    public_coffee, and the Python readers of a release built before the columns (coffeedata.catalog renders this file
    with jinja2, so plain SQL only: no ref(), var() or other dbt context in here).
    - current: listed now, not the roaster's archived back catalog;
    - retail_current: current, and not wholesale (a roaster's wholesale twin of a retail coffee): what the site, the
      roasters' counts and the volume metrics count;
    - single_origin: retail_current, not a blend, origin known: what the market tables count.
    What they compute from is given to them, by default the columns of these names. -#}
{% macro is_current(is_listed='is_listed', catalog_status='catalog_status') -%}
({{ is_listed }} and {{ catalog_status }} <> 'archived')
{%- endmacro %}

{% macro is_retail_current(is_listed='is_listed', catalog_status='catalog_status', is_wholesale='is_wholesale') -%}
({{ is_current(is_listed, catalog_status) }} and not {{ is_wholesale }})
{%- endmacro %}

{% macro is_single_origin(
    is_listed='is_listed', catalog_status='catalog_status', is_wholesale='is_wholesale', is_blend='is_blend',
    origin_country='origin_country'
) -%}
({{ is_retail_current(is_listed, catalog_status, is_wholesale) }} and not {{ is_blend }}
 and {{ origin_country }} is not null)
{%- endmacro %}
