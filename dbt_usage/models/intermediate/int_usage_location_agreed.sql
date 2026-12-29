-- One row per event: the place its IP prefix's whole block resolves to in the pinned DB-IP file (config/geo.lock).
-- The only model that reads ip_prefix, and it doesn't pass it on (design section 4).
--
-- Consensus, never a guess: the collector keeps only the block, and a block can hold ranges naming several places.
-- The event gets the city only if every range that overlaps the block names it, else the region if they all name one
-- region, else the country if they all name one country, else nothing. The ranges don't overlap one another
-- (geo.prepare_dbip refuses a file where they do), so those of a block stand in a row, from the first that ends in
-- it or after it to the last that starts in it or before it. They all name one place where these two stand in one
-- run of that place (int_geo_ranges); in a gap the first stands after the last. One query, so nothing of the address
-- or of the places its block might be is stored. By hand for that reason: by contract each join would be a table.
{%- set same = 'first.ip_start <= last.ip_start and first.country = last.country' %}
{%- set same_region = same ~ ' and first.region = last.region' %}
{%- set same_city = same_region ~ ' and first.city = last.city and first.city_run = last.city_run' %}
select
    e.event_id,
    case when {{ same }} and first.country_run = last.country_run then last.country end as country,
    case when {{ same_region }} and first.region_run = last.region_run then last.region end as region,
    case when {{ same_city }} then last.city end as city,
    lower(case when {{ same_city }} then last.city end) as city_key
from {{ ref('stg_usage_ip_prefixes') }} as e
asof left join {{ ref('int_geo_ranges') }} as last on {{ block_end('e.ip_prefix') }} >= last.ip_start
asof left join {{ ref('int_geo_ranges') }} as first on {{ block_start('e.ip_prefix') }} <= first.ip_end
