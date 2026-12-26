-- Weekly price / stock / listing changes for public coffees.
select
    e.run_date, e.coffee_id, e.roaster_id, e.variant_id, e.event, e.price_usd,
    e.previous_price_usd, e.available, {{ release_columns() }}
from {{ ref('fct_price_event') }} as e
-- public roasters, coffees with a safe link
where exists (select 1 from {{ ref('public_coffee') }} as c where c.coffee_id = e.coffee_id)
