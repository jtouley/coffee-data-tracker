{%- set fields = ['name', 'city', 'state'] -%}
-- One row per roaster the lake's registry records name (stg_registry_records): what they say together.
-- name, city and state are picked twice: from the open records alone (is_open_source: Overture, curated, manual) and
-- from every record. arg_max skips nulls, so each is the newest non-null value per field, and two fields can come
-- from different records; int_registry_picked decides which pick a roaster gets. A tie in added_at goes to the value
-- itself, and sources are listed alphabetically: the same lake builds the same table whatever order it is read in.
select
    roaster_id,
    {%- for f in fields %}
    arg_max({{ f }}, (added_at, {{ f }})) filter (where is_open_source) as open_{{ f }},
    arg_max({{ f }}, (added_at, {{ f }})) as {{ f }},
    {%- endfor %}
    max(locations) as locations, bool_or(opted_out) as opted_out,
    string_agg(distinct source, '+' order by source) as sources, {{ is_open_source('sources') }} as has_open_source,
    min(added_at) as first_added, min(added_at) filter (where opted_out) as opted_out_at
from {{ ref('stg_registry_records') }}
group by roaster_id
