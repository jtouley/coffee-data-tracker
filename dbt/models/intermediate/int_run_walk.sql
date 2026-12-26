-- Which batch counts for each roaster-week with a successful fetch, and whether the week counts at all.
-- A "successful" fetch can still be wrong (a store that cut its catalog short, an adapter bug), and in history
-- that reads as half a roaster's coffees being removed. So a suspect week (suspect_run) is held out of the
-- history, like an outage, until someone accepts it (coffeedata override). The baseline only ever learns from
-- counted weeks, so a store that stays broken stays flagged instead of becoming its own new normal. Raw batches are
-- never touched; this only decides which batch counts. int_run_quality reports the result.
-- Walk each roaster's weeks in order (int_run_picks.week), carrying the product counts of its last 4 counted weeks.
-- It starts before the first week, with none: a first week has no baseline, so it is never suspect.
with recursive walk as (
    select
        roaster_id, 0 as week, cast([] as bigint[]) as baseline, true as counted, cast([] as bigint[]) as history
    from {{ ref('int_run_picks') }}
    where week = 1
    union all
    select
        p.roaster_id, p.week, w.history as judged_against,
        case
            when p.override_action = 'reject' then false
            when p.override_action = 'accept' or p.pinned then true
            -- A partial catalog (partial) is short by design: never suspect, and never part of the baseline.
            when p.partial then true
            -- a use_batch whose batch doesn't exist or failed is no override at all
            else not {{ suspect_run(
                    'p.products', 'w.history', var('suspect_min_products'), var('suspect_drop_ratio')
                ) }}
        end as counts,
        case when counts and not p.partial then list_concat(judged_against, [p.products])[-4:] else judged_against end
    from walk as w
    inner join {{ ref('int_run_picks') }} as p on p.roaster_id = w.roaster_id and p.week = w.week + 1
)
-- history: the product counts of the counted weeks before this one, the baseline it was judged against.
select
    p.roaster_id, p.run_date, p.batch_id, p.fetched_at, p.products, p.coffees, p.partial, w.baseline as history,
    p.override_action, p.override_reason, w.counted
from {{ ref('int_run_picks') }} as p
inner join walk as w on w.roaster_id = p.roaster_id and w.week = p.week
