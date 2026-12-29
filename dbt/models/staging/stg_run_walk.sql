-- Which batch counts for each roaster-week with a successful fetch, and whether the week counts at all.
-- A "successful" fetch can still be wrong (a store that cut its catalog short, an adapter bug), and in history
-- that reads as half a roaster's coffees being removed. So a suspect week (suspect_run) is held out of the
-- history, like an outage, until someone accepts it (coffeedata override) or, when it read some products, until the
-- drop has lasted suspect_accept_weeks weeks: a drop of a week or two is often a bad read, and holding a lasting one
-- for good kept coffees listed, at their old prices, that the store no longer had (eval/run_quality). An empty week
-- never counts by itself: a store that closed, moved or can't be read by its adapter any more looks the same, and
-- nobody saw its coffees removed. stg_runs ends a listing no counted week has confirmed for a while. Raw batches are never touched; this only
-- decides which batch counts. stg_run_quality reports the result.
with recursive ok as (
    select roaster_id, run_date, batch_id, fetched_at, products, coffees, partial
    from {{ ref('stg_fetches') }}
    where status = 'ok'
),
o as (select * from {{ ref('stg_run_overrides') }}),
-- The latest successful batch of the week, unless an override pins another of that week's batches. A complete
-- batch wins over a partial one (a secondary crawler's later, partial read never replaces a complete one). Two
-- batches fetched in the same second: the later batch id, so the pick never depends on the order rows are read.
picked as (
    select ok.*, coalesce(o.action = 'use_batch' and ok.batch_id = o.batch_id, false) as pinned
    from ok left join o using (roaster_id, run_date)
    qualify row_number() over (
        partition by ok.roaster_id, ok.run_date order by pinned desc, ok.partial, ok.fetched_at desc, ok.batch_id desc
    ) = 1
),
seq as (
    select p.*, o.action as override_action, o.reason as override_reason,
        row_number() over (partition by p.roaster_id order by p.run_date) as rn
    from picked p left join o using (roaster_id, run_date)
),
-- Walk each roaster's weeks in order, carrying the product counts of its last 4 counted weeks (history) and the drop
-- being held out: how many weeks it has lasted (held), and its last read's size and week. A drop goes on while each
-- read is about the size of the one before (within suspect_drop_ratio, either way: 40, 40 then 12 is a new drop, not
-- a third week of the old one), and counts a calendar week once, however often the store was read in it. A rejected
-- week ends it: a person said these reads are wrong. A partial or an empty week says nothing about it.
walk as (
    select roaster_id, rn, []::bigint[] as prior, counted,
        0::bigint as held, null::bigint as held_products, null::date as held_week,
        case when counted and not partial then [products] else []::bigint[] end as history
    from (
        -- A first week has no baseline, so it is never suspect: it counts unless rejected. (A use_batch whose
        -- batch wasn't picked is no override, here as in later weeks.)
        select *, coalesce(override_action, '') <> 'reject' as counted
        from seq where rn = 1
    )
    union all
    select roaster_id, rn, prior, counted,
        case when no_news then held when counted or rejected then 0 else drop_weeks end as held,
        case when no_news then held_products when not (counted or rejected) then products end as held_products,
        case when no_news then held_week when not (counted or rejected) then week end as held_week,
        -- A partial catalog (partial) is short by design: never suspect, and never part of the baseline. A suspect
        -- week that counts is the store's new size: the baseline starts again from it.
        case
            when not counted or partial then prior
            when suspect then [products]
            else list_concat(prior, [products])[-4:]
        end as history
    from (
        select *,
            partial or (products = 0 and suspect and coalesce(override_action, '') not in ('accept', 'reject')
                and not pinned) as no_news,
            case
                when rejected then false
                when override_action = 'accept' or (override_action = 'use_batch' and pinned) then true
                when partial then true
                -- a use_batch whose batch doesn't exist or failed is no override at all
                else not suspect or (products > 0 and drop_weeks >= {{ var('suspect_accept_weeks') }})
            end as counted
        from (
            select *, coalesce(override_action, '') = 'reject' as rejected,
                case
                    when held > 0 and least(products, held_products)
                        >= {{ var('suspect_drop_ratio') }} * greatest(products, held_products)
                        then held + (week > held_week)::bigint
                    else 1
                end as drop_weeks
            from (
                select s.*, date_trunc('week', s.run_date)::date as week,
                    w.history as prior, w.held, w.held_products, w.held_week,
                    {{ suspect_run('s.products', 'w.history') }} as suspect
                from walk w join seq s on s.roaster_id = w.roaster_id and s.rn = w.rn + 1
            )
        )
    )
)
-- history: the product counts of the counted weeks before this one, the baseline it was judged against.
select
    s.roaster_id, s.run_date, s.batch_id, s.fetched_at, s.products, s.coffees, s.partial, w.prior as history,
    s.override_action, s.override_reason, w.counted
from seq s
join walk w using (roaster_id, rn)
