{# A share or a ratio with 6 decimals. #}
{% macro to_millionths(value) -%}
{{ covenant_round(value, 6) }}
{%- endmacro %}

{# The Wilson 95% interval of the share `ok` of `total` (1.959964 is the normal's 97.5% point). #}
{% macro wilson_low(ok, total) -%}
{{ wilson_bound(ok, total, '-') }}
{%- endmacro %}

{% macro wilson_high(ok, total) -%}
{{ wilson_bound(ok, total, '+') }}
{%- endmacro %}

{% macro wilson_bound(ok, total, sign) -%}
{%- set z = 1.959964 -%}
{%- set share = ok ~ ' / ' ~ total -%}
(
    {{ share }} + {{ z * z }} / (2 * {{ total }})
    {{ sign }} {{ z }} * sqrt(
        {{ share }} * (1 - {{ share }}) / {{ total }} + {{ z * z }} / (4 * {{ total }} * {{ total }})
    )
) / (1 + {{ z * z }} / {{ total }})
{%- endmacro %}
