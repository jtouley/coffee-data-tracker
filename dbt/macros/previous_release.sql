{#- The rows of a public table of the previously served release, below a query that gives none of this build's: the
    whole of what rpt_previous_* hold, or nothing when nothing was served. var previous_release is a folder with a copy
    of each table (<table>.parquet), and previous_release_columns {table: [<its columns>]}; both set by `coffeedata
    build` (coffeedata.build.previous_release), which copies them out of the build in use. The columns are var
    compared_columns, with this build's types: one the served file lacks (a release written before the column was
    added) is empty, and release_changes reports it (change 'schema'), so an older release still reconciles on the
    rest. -#}
{% macro and_the_served_rows(table) -%}
{%- set have = (var('previous_release_columns', {}) or {}).get(table) -%}
{%- if have -%}
union all by name
select {{ var('compared_columns')[table] | select('in', have) | join(', ') }}
from read_parquet('{{ var("previous_release") }}/{{ table }}.parquet', hive_partitioning = false)
{%- endif -%}
{%- endmacro %}

{#- The columns release_changes compares that the served `table` lacks (see previous_release). -#}
{% macro previous_release_missing(table) -%}
{%- set columns = var('compared_columns')[table] -%}
{%- set have = (var('previous_release_columns', {}) or {}).get(table) -%}
{{ return([] if not have else columns | reject('in', have) | list) }}
{%- endmacro %}

{#- A hash of a row's `columns` (nulls kept distinct from any value), to compare one row across two releases. -#}
{% macro row_hash(alias, columns) -%}
md5(concat_ws('|', {% for c in columns %}coalesce(cast({{ alias }}.{{ c }} as varchar), '<null>'){{ ', ' if not loop.last }}{% endfor %}))
{%- endmacro %}

{#- The copy of one of the served release's public tables, when it is there to read, else none. The rules
    (dec_previous_release, dec_previous_coffees) run in the gate, unlike release_changes: a served copy that is
    missing must never fail a build, so they read none and raise no flag that needs it. -#}
{% macro served_file(table) -%}
{%- set have = (var('previous_release_columns', {}) or {}).get(table) -%}
{%- set path = var('previous_release') ~ '/' ~ table ~ '.parquet' if have else none -%}
{%- if not path or not execute -%}{{ return(path) }}{%- endif -%}
{%- set found = run_query("select count(*) from glob('" ~ path | replace("'", "''") ~ "')") -%}
{{ return(path if found.columns[0].values()[0] > 0 else none) }}
{%- endmacro %}
