-- One row per product (coffee_id): whether its store lists it now, and whether a shopper can buy it. Every product is
-- kept either way: a sold-out one the roaster tags as archived or a past offering is history, not out for now.
select
    l.coffee_id, run.is_current as is_listed,
    run.is_current and coalesce(p.any_available, false) as in_stock,
    case
        when not run.is_current then 'delisted'
        when p.any_available and {{ is_preorder('l.tags', 'l.run_date') }} then 'preorder'
        when p.any_available then 'available'
        when {{ is_past_offering('l.tags') }} then 'archived'
        else 'sold_out'
    end as catalog_status
from {{ ref('int_latest_records') }} as l
inner join {{ ref('int_runs') }} as run on run.roaster_id = l.roaster_id and run.run_date = l.run_date
left join {{ ref('int_coffee_prices') }} as p on p.coffee_id = l.coffee_id
