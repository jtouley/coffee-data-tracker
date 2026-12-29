-- One row per roaster-week that counts in history (stg_run_quality: the latest successful batch, or the one an
-- override pins, and not a suspect run nobody has accepted), so re-running a week never double-counts.
-- prev/next_run give each roaster's run sequence; prev/next_complete_run skip its partial runs (a partial catalog
-- can't show that a product is gone, so fct_price_event reads removals and relistings against complete runs only).
-- is_current: a product seen in this run is listed now. That is the latest run, or any run since the latest
-- complete one: a partial run (a catalog read only in part) lists what it read and leaves the products it didn't
-- read as they were, instead of delisting them. Without partial runs it equals is_latest_run, and the
-- prev/next_complete_run columns equal prev/next_run. A roaster whose counted runs are all partial has every run
-- current: nothing it ever listed is delisted until a complete run lands.
-- No run is current once unread_delist_weeks crawled weeks in a row read none of the roaster's products: a store that
-- closed, moved or refuses us would otherwise stay listed, and in stock, for good. It is listed again by its next week
-- that counts, not by one held out as suspect, though such a week did read some products and so stops the count before
-- then. A rejected week counts as missing, and an empty one read none. A crawled week is one in which the connector that
-- last read the roaster read any store, so a crawl that didn't run delists nobody, then or later. The roaster's history
-- is kept.
with crawled as (
    select distinct adapter, date_trunc('week', run_date) as week from {{ ref('stg_fetches') }} where status = 'ok'
),
reads as (
    select q.roaster_id, date_trunc('week', q.run_date) as week, f.adapter,
        lead(date_trunc('week', q.run_date)) over (partition by q.roaster_id order by q.run_date) as next_read,
        max(q.run_date) filter (where q.counted) over (partition by q.roaster_id) <= q.run_date as since_counted
    from {{ ref('stg_run_quality') }} q
    join {{ ref('stg_fetches') }} f
        on f.roaster_id = q.roaster_id and f.run_date = q.run_date and f.batch_id = q.batch_id and f.status = 'ok'
    where coalesce(q.products, 1) > 0 and q.override_action is distinct from 'reject'
),
lapses as (
    select r.roaster_id
    from reads r
    join crawled c on c.adapter = r.adapter and c.week > r.week and (r.next_read is null or c.week < r.next_read)
    where r.since_counted
    group by r.roaster_id, r.week
    having count(distinct c.week) >= {{ var('unread_delist_weeks') }}
),
counted as (
    select roaster_id, run_date, batch_id, fetched_at, partial,
        roaster_id in (select roaster_id from lapses) as lapsed
    from {{ ref('stg_run_quality') }} where counted
)
select
    roaster_id, run_date, batch_id, fetched_at, partial,
    lag(run_date) over w as prev_run,
    lead(run_date) over w as next_run,
    max(run_date) filter (where not partial) over (
        partition by roaster_id order by run_date rows between unbounded preceding and 1 preceding
    ) as prev_complete_run,
    min(run_date) filter (where not partial) over (
        partition by roaster_id order by run_date rows between 1 following and unbounded following
    ) as next_complete_run,
    run_date = max(run_date) over (partition by roaster_id) as is_latest_run,
    not lapsed and run_date >= coalesce(
        max(run_date) filter (where not partial) over (partition by roaster_id),
        min(run_date) over (partition by roaster_id)
    ) as is_current
from counted
window w as (partition by roaster_id order by run_date)
