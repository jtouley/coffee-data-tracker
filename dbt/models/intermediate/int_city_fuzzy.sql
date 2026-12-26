{%- set fuzzy_min = var('city_fuzzy_min', none) -%}
-- One row per roaster whose city has no exact place (int_city_exact) and at least one place in its state whose key is
-- this similar to it (Jaro-Winkler, var city_fuzzy_min). Empty unless the var is set, and it isn't: on the served
-- release the match was wrong more often than right at every threshold tried (eval/locations/README.md: Havertown
-- read as Shavertown, Boise as Boise City).
{%- if fuzzy_min is none %}
select cast(null as varchar) as roaster_id, 0 as places, cast(null as varchar) as place
where false
{%- else %}
select t.roaster_id, count(distinct p.name) as places, min(p.name) as place
from {{ ref('int_city_tidied') }} as t
inner join {{ ref('us_places') }} as p on p.state = t.state
where jaro_winkler_similarity(t.city_key, {{ city_key('p.name') }}) >= {{ fuzzy_min }}
    and not exists (select 1 from {{ ref('int_city_exact') }} as e where e.roaster_id = t.roaster_id)
group by t.roaster_id
{%- endif %}
