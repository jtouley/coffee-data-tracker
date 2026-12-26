-- One row per event, as the collector stored it (raw, design section 0), deduplicated by event_id. The masked
-- address is left out: only stg_usage_ip_prefixes carries it, and only int_usage_location reads that (design
-- section 4).
-- A raw row with no event_id is dropped here; usage_rows_without_event_id (warn) counts them.
select
    cast(event_id as varchar) as event_id,
    -- a zone-aware timestamp is read as UTC; a plain one is UTC already (the collector writes server time)
    cast(received_at as timestamp) as received_at,
    cast(cast(received_at as timestamp) as date) as received_date,
    cast(date_trunc('week', cast(received_at as timestamp)) as date) as week,
    cast(event as varchar) as event, cast(surface as varchar) as surface, cast(release as varchar) as release,
    cast(device as varchar) as device, cast(query as varchar) as query, cast(cities as varchar[]) as cities,
    cast(states as varchar[]) as states, cast(origin as varchar) as origin, cast(process as varchar) as process,
    cast(state as varchar) as state, cast(in_stock as boolean) as in_stock, cast(sort as varchar) as sort,
    cast(results_n as integer) as results_n, cast(zero_results as boolean) as zero_results,
    cast(roaster_id as varchar) as roaster_id, cast(coffee_id as varchar) as coffee_id, cast(rank as integer) as rank,
    cast(source as varchar) as source, cast(referrer_domain as varchar) as referrer_domain,
    cast(utm_source as varchar) as utm_source, cast(utm_medium as varchar) as utm_medium,
    cast(utm_campaign as varchar) as utm_campaign, coalesce(cast(bot as boolean), false) as bot
from {{ usage_raw() }}
{{ one_copy_per_event() }}
