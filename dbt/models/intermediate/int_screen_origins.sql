-- One row per screen and origin country among its named coffees, with how many name it.
select screen_id, origin_country, count(*) as coffees
from {{ ref('int_screen_products') }}
where named and origin_country is not null
group by screen_id, origin_country
