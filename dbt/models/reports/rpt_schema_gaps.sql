-- One row per compared table the served release lacks, and per compared column a table of it lacks (the release was
-- written before the column was added): what couldn't be compared in full. None when nothing is served.
{%- set served = var('previous_release_columns', {}) or {} %}
{%- for table in ['public_coffee', 'public_price_event', 'public_roaster', 'public_market_weekly'] if served %}
{%- if table not in served %}
select '{{ table }}' as table_name, '{{ table }}' as item, 'missing_table' as reason
union all by name
{%- else %}
{%- for c in previous_release_missing(table) %}
select '{{ table }}' as table_name, '{{ c }}' as item, 'missing_column:{{ c }}' as reason
union all by name
{%- endfor %}
{%- endif %}
{%- endfor %}
select cast(null as varchar) as table_name, cast(null as varchar) as item, cast(null as varchar) as reason
where false
