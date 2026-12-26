{%- set coffees = served_file('public_coffee') %}
-- One row per coffee in the public_coffee customers get now (macro served_file: none when nothing is served).
{% if coffees -%}
select coffee_id from read_parquet('{{ coffees }}', hive_partitioning = false)
{%- else -%}
select cast(null as varchar) as coffee_id where false
{%- endif %}
