-- One row per origin country and spelling of a region of it among the catalog's coffees, with how many carry it.
select
    o.origin_country, o.origin_region, {{ origin_region_key('o.origin_region') }} as region_key, count(*) as coffees
from {{ ref('dec_catalog') }} as c
inner join {{ ref('int_coffee_origins') }} as o on o.coffee_id = c.coffee_id
where o.origin_region is not null
group by o.origin_country, o.origin_region
