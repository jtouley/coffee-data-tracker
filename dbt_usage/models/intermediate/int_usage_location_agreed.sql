-- One row per event: the place its IP prefix's whole block resolves to in the pinned DB-IP file (config/geo.lock).
-- The only model that reads ip_prefix, and it doesn't pass it on (design section 4).
--
-- Consensus, never a guess: the collector keeps only the block, and a block can hold ranges naming several places.
-- Every range that overlaps the block is read (the ranges don't overlap one another: geo.prepare_dbip refuses a file
-- where they do); the event gets the city only if they all name one city, else the region if they all name one
-- region, else the country if they all name one country, else nothing. One query, so nothing of the address or of
-- the places its block might be is stored. By hand: pairs and a grain can't stand in one table.
{%- set country = agreed('r.country') %}
{%- set region = 'if(' ~ country ~ ' is not null, ' ~ agreed('r.region') ~ ', null)' %}
{%- set city = 'if(' ~ country ~ ' is not null and ' ~ agreed('r.region') ~ ' is not null, ' ~ agreed('r.city') ~ ', null)' %}
select
    e.event_id,
    {{ country }} as country,
    {{ region }} as region,
    {{ city }} as city,
    lower({{ city }}) as city_key
from {{ ref('stg_usage_ip_prefixes') }} as e
left join {{ ref('int_geo_ranges') }} as r
    on {{ block_start('e.ip_prefix') }} <= r.ip_end and {{ block_end('e.ip_prefix') }} >= r.ip_start
group by e.event_id
