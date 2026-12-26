-- One row per roaster and run whose fetch brought products: how many, how many of them had a priced variant (null when the
-- week has no snapshots, e.g. a rejected roaster-week, so it says nothing about prices), and the same of the roaster's
-- previous such run.
with priced as (
    select
        roaster_id, run_date,
        count(distinct product_id) filter (
            where list_bool_or(list_transform(variants, lambda v: coalesce(v.price_usd > 0, false)))
        ) as products
    from {{ ref('int_snapshots') }}
    group by roaster_id, run_date
)
select
    r.roaster_id, r.run_date, r.products, p.products as priced,
    lag(r.products) over roaster_runs as previous_products,
    lag(p.products) over roaster_runs as previous_priced
from {{ ref('int_roaster_runs') }} as r
left join priced as p on p.roaster_id = r.roaster_id and p.run_date = r.run_date
where r.read_catalog
window roaster_runs as (partition by r.roaster_id order by r.run_date)
