{#- The process a coffee counts under in the market: its own, or 'unknown' when it states none. -#}
{% macro market_process(process) -%}
coalesce({{ process }}, 'unknown')
{%- endmacro %}

{#- A market's prices per 100 g, summed up alike for every US coffee (mart_market) and the public ones
    (public_market_weekly): the 10th percentile, the median and the 90th, to the cent. -#}
{% macro low_price(price) -%}
{{ covenant_round('quantile_cont(' ~ price ~ ', 0.1)', 2) }}
{%- endmacro %}

{% macro middle_price(price) -%}
{{ covenant_round('median(' ~ price ~ ')', 2) }}
{%- endmacro %}

{% macro high_price(price) -%}
{{ covenant_round('quantile_cont(' ~ price ~ ', 0.9)', 2) }}
{%- endmacro %}
