{#- The catalog rules (flag_verdict_flip, dec_catalog_candidates) run in the gate, so a served copy that is gone reads
    as nothing served (macro served_file): it must never fail a build. -#}
{%- set coffees = served_file('public_coffee') %}
{%- set dated = 'last_seen' in ((var('previous_release_columns', {}) or {}).get('public_coffee') or []) %}
-- One row: the release customers get now, which this build's catalog is compared with. run_date: the run it is of (var
-- previous_release_run_date, else the last its coffees were seen in); null when nothing is served. has_coffees: its
-- coffees are there to compare with.
select
    coalesce(
        cast(nullif('{{ var("previous_release_run_date", "") }}', '') as date),
        {% if coffees and dated %}(select max(last_seen) from read_parquet('{{ coffees }}', hive_partitioning = false))
        {%- else %}cast(null as date){% endif %}
    ) as run_date,
    {{ 'true' if coffees else 'false' }} as has_coffees
