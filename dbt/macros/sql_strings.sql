-- A list of strings as SQL literals, comma-separated, quotes doubled: for the `in (...)` of
-- macro metrics_out_of_band.
{% macro sql_strings(values) -%}
{%- for v in values %}'{{ v | replace("'", "''") }}'{{ ", " if not loop.last }}{% endfor -%}
{%- endmacro %}
