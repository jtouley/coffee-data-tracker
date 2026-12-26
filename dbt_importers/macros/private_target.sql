{#- Run first (on-run-start), so a run aimed anywhere else never writes a table. The private database is only ever
    build/importers.duckdb, relative to the checkout (importers.DB; importers.private_db checks that it isn't a public
    database, a link or inside a public folder), and while it is built covenant's warehouse in the folder beside it
    (importers.BUILDS). It holds nothing but this project's own models and dbt's work tables for them
    (<model>__dbt_tmp, <model>__dbt_backup), which an interrupted build can leave behind. A COVENANT_WAREHOUSE naming
    the main build's database, the served release's, a public folder or any other file stops the run here. -#}
{% macro refuse_unless_private_target() %}
    {%- set fixed = 'build/importers.duckdb' -%}
    {%- set building = '/build/importers-build/builds/build-[0-9a-f]{64}/warehouse[.]duckdb$' -%}
    {%- if target.path != fixed and not modules.re.search(building, target.path) -%}
        {{ exceptions.raise_compiler_error(
            "COVENANT_WAREHOUSE is " ~ target.path ~ ": the importers project builds only into " ~ fixed
            ~ ", never the main build's, the served release's or a public folder's database"
        ) }}
    {%- endif -%}
    {%- if execute -%}
        {%- set own = [] -%}
        {%- for node in graph.nodes.values() if node.resource_type == 'model' and node.package_name == project_name -%}
            {%- do own.append(node.name) -%}
        {%- endfor -%}
        {%- set found = run_query("select table_name from information_schema.tables") -%}
        {%- set foreign = [] -%}
        {%- for row in found.rows if row[0] not in own -%}
            {%- set work = [] -%}
            {%- for suffix in ['__dbt_tmp', '__dbt_backup'] if row[0].endswith(suffix) and row[0][:-(suffix | length)] in own -%}
                {%- do work.append(suffix) -%}
            {%- endfor -%}
            {%- if not work -%}
                {%- do foreign.append(row[0]) -%}
            {%- endif -%}
        {%- endfor -%}
        {%- if foreign -%}
            {{ exceptions.raise_compiler_error(
                fixed ~ " holds tables the importers project doesn't own (" ~ foreign | join(', ') ~ "): refusing"
            ) }}
        {%- endif -%}
    {%- endif -%}
{% endmacro %}
