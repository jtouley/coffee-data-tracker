{#- Read every file of a lake table, from the folder a build's files are laid out in (COVENANT_STAGED, one folder per
    table as in the lake; coffeedata.build.lake_files). A lake folder itself has that layout too. -#}
{% macro lake(table) -%}
{%- set globs = {
    'snapshots': 'snapshots/*/*.parquet', 'bodies': 'bodies/*/*.parquet', 'fetches': 'fetches/*/*.parquet',
    'probes': 'probes/*/*.parquet', 'registry': 'registry/*/*.parquet', 'candidates': 'candidates/*/*.parquet',
    'screens': 'screens/*/*.parquet', 'screen_products': 'screen_products/*/*.parquet',
    'screen_verdicts': 'screen_verdicts/*/*.parquet',
    'enrichments': 'enrichments/*/*/*.parquet',
    'llm_batches': 'llm_batches/*/*.parquet', 'verdicts': 'verdicts/*/*.parquet', 'shots': 'shots/*.parquet', 'equipment': 'equipment/*.parquet',
    'bags': 'bags/*.parquet', 'photos': 'photos/*.parquet',
    'run_overrides': 'run_overrides/*.parquet', 'builds': 'builds/*/*.parquet',
    'run_manifests': 'run_manifests/*/*.parquet', 'serving_log': 'serving_log/*.parquet'} -%}
read_parquet('{{ env_var("COVENANT_STAGED", "lake") }}/{{ globs[table] }}', union_by_name = true, hive_partitioning = false)
{%- endmacro %}
