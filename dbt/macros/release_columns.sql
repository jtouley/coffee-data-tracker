{#- Lineage on every table a release serves: which build produced the row (covenant's id of it) and which weekly run
    that build checked (var as_of_run, `coffeedata build`); null in a plain `dbt build`. -#}
{% macro release_columns() -%}
nullif('{{ env_var("COVENANT_BUILD_ID", "") }}', '') as release_build_id,
cast(nullif('{{ var("as_of_run") }}', '') as date) as release_run_date
{%- endmacro %}
