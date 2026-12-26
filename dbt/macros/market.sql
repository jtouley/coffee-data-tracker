{#- One cell of the market (origin x process), measured the same way wherever it is: mart_market over every US
    roaster's coffees, public_market_weekly over the public ones. `c`: the alias of the coffees counted. -#}
{% macro market_measures(c) -%}
count(*) as coffees, count(distinct {{ c }}.roaster_id) as roasters,
    count(*) filter (where {{ c }}.in_stock) as in_stock,
    {{ covenant_round('median(' ~ c ~ '.price_per_100g)', 2) }} as median_price_per_100g,
    {{ covenant_round('quantile_cont(' ~ c ~ '.price_per_100g, 0.1)', 2) }} as p10_price_per_100g,
    {{ covenant_round('quantile_cont(' ~ c ~ '.price_per_100g, 0.9)', 2) }} as p90_price_per_100g
{%- endmacro %}

{#- The process a coffee counts under in the market: its own, or 'unknown' when it states none. -#}
{% macro market_process(process) -%}
coalesce({{ process }}, 'unknown')
{%- endmacro %}
