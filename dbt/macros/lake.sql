{#- Read every file of a lake table, from the folder a build's files are laid out in (COVENANT_STAGED, one folder per
    table as in the lake; coffeedata.build.lake_files). A lake folder itself has that layout too.
    Four raw tables are no part of the lake: a build is handed each as one file, which a variable names (`handed`).
    Without the variable there are no rows. A file it names that is missing or can't be read stops the build. -#}
{% macro lake(table) -%}
{%- set handed = {
    'owner_decisions': var('decisions_path', ''), 'keyword_filters': var('prefilter_path', ''),
    'roaster_list': var('config_dir') ~ '/roasters.csv', 'chain_overrides': var('chains_path')} -%}
{%- if table in handed -%}
{{ handed_file(handed[table]) }}
{%- else -%}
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
{%- endif -%}
{%- endmacro %}

{#- One file as a relation: Parquet, or CSV with every value as its text. Without a path, the columns of the contract
    whose model asks, and no row. -#}
{% macro handed_file(path) -%}
{%- if not path -%}
(select{% for c in model.columns.values() %} cast(null as {{ c.data_type }}) as "{{ c.name }}"{{ "," if not loop.last }}{% endfor %} where false)
{%- elif path.endswith('.csv') -%}
read_csv('{{ path | replace("'", "''") }}', header = true, all_varchar = true)
{%- else -%}
read_parquet('{{ path | replace("'", "''") }}')
{%- endif -%}
{%- endmacro %}
