{#- Every raw file of the importers dataset, from the folder covenant lays out for this build (COVENANT_STAGED, one
    folder per table; importers.build names the files). -#}
{% macro importer_raw() -%}
read_parquet('{{ env_var("COVENANT_STAGED", "none") }}/importer_raw/**/*.parquet', union_by_name = true, hive_partitioning = false)
{%- endmacro %}
