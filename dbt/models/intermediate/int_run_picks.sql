-- One row per roaster-week with a successful fetch: the batch picked for it, before anything says whether it counts
-- (int_run_walk). The latest successful batch of the week, unless an override pins another of that week's batches. A
-- complete batch wins over a partial one (a secondary crawler's later, partial read never replaces a complete one). Two
-- batches fetched in the same second: the later batch id, so the pick never depends on the order rows are read.
select
    f.roaster_id, f.run_date, f.batch_id, f.fetched_at, f.products, f.coffees, f.partial,
    o.action as override_action, o.reason as override_reason,
    coalesce(o.action = 'use_batch' and f.batch_id = o.batch_id, false) as pinned,
    dense_rank() over (partition by f.roaster_id order by f.run_date) as week
from {{ ref('stg_fetches') }} as f
left join {{ ref('stg_run_overrides') }} as o on o.roaster_id = f.roaster_id and o.run_date = f.run_date
where f.status = 'ok'
qualify row_number() over (
        partition by f.roaster_id, f.run_date order by pinned desc, f.partial asc, f.fetched_at desc, f.batch_id desc
    ) = 1
