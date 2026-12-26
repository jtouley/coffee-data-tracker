{#- One public table of the previously served release, or none of its rows when nothing was served.
    var previous_release is a folder with a copy of each (<table>.parquet), and previous_release_columns
    {table: [<its columns>]}; both set by `coffeedata build` (coffeedata.build.previous_release), which copies them
    out of the build in use. The columns are var compared_columns: one the served file lacks (a release
    written before the column was added) reads as a typed null, and release_changes reports it (change 'schema'), so
    an older release still reconciles on the rest. A model that calls this declares its ref to the table in a
    depends_on comment: the ref here is only reached while dbt runs. -#}
{% macro previous_release(table) -%}
{%- set columns = var('compared_columns')[table] -%}
{%- set have = (var('previous_release_columns', {}) or {}).get(table) -%}
{%- if have -%}
{%- set types = {} -%}
{%- if execute -%}
  {%- for c in adapter.get_columns_in_relation(ref(table)) -%}{%- do types.update({c.name: c.dtype}) -%}{%- endfor -%}
{%- endif -%}
select {% for c in columns -%}
  {%- if c in have %}{{ c }}{% else %}cast(null as {{ types.get(c, 'varchar') }}) as {{ c }}{% endif %}
  {{- ', ' if not loop.last }}
{%- endfor %}
from read_parquet('{{ var("previous_release") }}/{{ table }}.parquet', hive_partitioning = false)
{%- else -%}
select {{ columns | join(', ') }} from {{ ref(table) }} where false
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
