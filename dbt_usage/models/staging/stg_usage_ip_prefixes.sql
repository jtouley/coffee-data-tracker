-- One row per event: its IP prefix, as masked at collection (IPv4 /24, IPv6 /40). The only model besides raw that
-- holds the prefix, and only int_usage_location_agreed reads it (ip_prefix_only_in_location; design section 4).
-- By hand: covenant writes tables, and this may be none, so that the prefix stays in raw alone (dbt_project.yml).
-- Of an event the collector stored twice it takes the copy that stg_usage_events takes: the same order first.
select event_id, ip_prefix
from {{ covenant_files('usage_events', {
    'event_id': 'VARCHAR', 'received_at': 'TIMESTAMP WITH TIME ZONE', 'event': 'VARCHAR', 'surface': 'VARCHAR',
    'release': 'VARCHAR', 'device': 'VARCHAR', 'query': 'VARCHAR', 'cities': 'VARCHAR[]', 'states': 'VARCHAR[]',
    'origin': 'VARCHAR', 'process': 'VARCHAR', 'state': 'VARCHAR', 'in_stock': 'BOOLEAN', 'sort': 'VARCHAR',
    'results_n': 'INTEGER', 'zero_results': 'BOOLEAN', 'roaster_id': 'VARCHAR', 'coffee_id': 'VARCHAR',
    'rank': 'INTEGER', 'source': 'VARCHAR', 'referrer_domain': 'VARCHAR', 'utm_source': 'VARCHAR',
    'utm_medium': 'VARCHAR', 'utm_campaign': 'VARCHAR', 'bot': 'BOOLEAN', 'ip_prefix': 'VARCHAR'
}) }}
where event_id is not null
qualify row_number() over (
        partition by event_id
        order by
            received_at, bot, event, surface, release, device, query, cities, states, origin, process, state, in_stock,
            sort, results_n, zero_results, roaster_id, coffee_id, rank, source, referrer_domain, utm_source, utm_medium,
            utm_campaign, ip_prefix
    ) = 1
