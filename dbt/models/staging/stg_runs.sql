-- One row per roaster-week that counts in history (stg_run_quality: the latest successful batch, or the one an
-- override pins, and not a suspect run nobody has accepted), so re-running a week never double-counts.
-- prev/next_run give each roaster's run sequence; prev/next_complete_run skip its partial runs (a partial catalog
-- can't show that a product is gone, so fct_price_event reads removals and relistings against complete runs only).
-- is_current: a product seen in this run is listed now. That is the latest run, or any run since the latest
-- complete one: a partial run (a catalog read only in part) lists what it read and leaves the products it didn't
-- read as they were, instead of delisting them. Without partial runs it equals is_latest_run, and the
-- prev/next_complete_run columns equal prev/next_run. A roaster whose counted runs are all partial has every run
-- current: nothing it ever listed is delisted until a complete run lands.
-- No run is current once unread_delist_weeks weeks have passed since the last week that read any of the roaster's
-- products: a store that closed, moved or refuses us would otherwise stay listed, and in stock, for good. A week held
-- out as suspect did read them; a rejected one counts as missing, and an empty one read none. A week with no
-- successful fetch of any roaster isn't one of them, so a crawl that didn't run delists nobody, then or later. The
-- roaster's history is kept.
with weeks as (
    select *, dense_rank() over (order by date_trunc('week', run_date)) as week_no,
        coalesce(products, 1) > 0 and override_action is distinct from 'reject' as read_products
    from {{ ref('stg_run_quality') }}
),
lapses as (
    select *,
        max(week_no) over () - coalesce(max(week_no) filter (where read_products) over (partition by roaster_id), 0)
            >= {{ var('unread_delist_weeks') }} as lapsed
    from weeks
),
counted as (
    select roaster_id, run_date, batch_id, fetched_at, partial, lapsed from lapses where counted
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
