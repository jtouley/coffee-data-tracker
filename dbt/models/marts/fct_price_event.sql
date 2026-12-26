-- Changes between consecutive *successful* fetches of a roaster, per bag size: what dec_price_observations sees at each
-- observation, and the bags gone since.
with events as (
    select
        run_date, fetched_at, coffee_id, roaster_id, variant_id, event, price_usd, previous_price_usd,
        previous_price_run, available
    from {{ ref('dec_price_observations') }}
    where event is not null
    union all by name
    -- Gone from the roaster's next complete successful fetch: removed as of that run. A partial run in between
    -- (a catalog read only in part) can't show a bag is gone, so it never removes one (int_runs.next_complete_run;
    -- without partial runs it is next_run).
    select
        r.run_date, r.fetched_at, o.coffee_id, o.roaster_id, o.variant_id, 'removed' as event,
        cast(null as double) as price_usd, o.price_usd as previous_price_usd, o.run_date as previous_price_run,
        false as available
    from {{ ref('dec_price_observations') }} as o
    inner join {{ ref('int_runs') }} as r on r.roaster_id = o.roaster_id and r.run_date = o.next_complete_run
    where o.next_run is null or o.next_run > o.next_complete_run
)
select
    run_date, fetched_at, coffee_id, roaster_id, variant_id, event, price_usd, previous_price_usd, previous_price_run,
    available, {{ release_columns() }}
from events
