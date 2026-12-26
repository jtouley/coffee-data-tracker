{#- What a bag costs per 100 g, in US dollars. -#}
{% macro price_per_100g(price_usd, grams) -%}
round({{ price_usd }} / {{ grams }} * 100, 2)
{%- endmacro %}

{#- A bag whose price per 100 g means something to a shopper: 150 to 2,500 g, priced, and $0.50 to $100 per 100 g. A
    price outside that is a misread weight or price, not a real bag. -#}
{% macro is_retail_bag(price_usd, grams) -%}
({{ grams }} between 150 and 2500 and {{ price_usd }} > 0 and {{ price_usd }} / {{ grams }} * 100 between 0.5 and 100)
{%- endmacro %}
