-- One row per roaster whose tidied city has the key (macro city_key) of a Gazetteer place in the roaster's own state:
-- that place's spelling (Saint Louis, MO is St. Louis; Mt Pleasant, SC is Mount Pleasant), and how many places share
-- the key. Never a place in another state, and a roaster with no state has none.
select t.roaster_id, count(distinct p.name) as places, min(p.name) as place
from {{ ref('int_city_tidied') }} as t
inner join {{ ref('us_places') }} as p on p.state = t.state and {{ city_key('p.name') }} = t.city_key
group by t.roaster_id
