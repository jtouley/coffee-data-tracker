-- Every city a mart names met the city floors (design section 5): city_min_population people in the pinned GeoNames
-- file, events on city_min_days distinct days in the window and city_min_week_events in the week; every city x facet
-- cell holds city_cell_min_events events; and no hidden count can be worked out from what is shown. The totals of a week
-- are published by other marts and a reader knows these rules, so which counts are hidden may tell nothing either:
-- only places of city_split_min_events events or more are split, all of them or none; each facet names the same values
-- at each, the largest totals first; and what is left over, at each place and at the small places together, is none or
-- city_cell_min_events or more, of two or more. tests/test_usage_floors.py tries every small table against the models.
-- Recomputed from int_usage_events, int_usage_event_places and the geo tables, not the marts' SQL: one query per rule.
-- Returns one row per breach.
{{ config(severity='error') }}
{%- set cell = var('city_cell_min_events') %}
{%- set split = var('city_split_min_events') %}
{%- set places = ref('mart_usage_locations_weekly') %}
{%- set facets = ref('mart_usage_city_facets_weekly') %}
with counted as (
    -- every facet's cells, as the events carry them: all have a surface and a device, one that carries a source has
    -- that, and the results (search, filter_state) have the filters'
    select e.week, p.country, p.region, p.city, f.facet, count(*) as events, case f.facet
        when 'surface' then coalesce(e.surface, 'unknown')
        when 'device' then coalesce(e.device, 'unknown')
        when 'origin' then coalesce(e.origin, 'any')
        when 'process' then coalesce(e.process, 'any')
        when 'in_stock' then case when e.in_stock then 'yes' else 'any' end
        when 'sort' then coalesce(e.sort, 'default')
        else case
            when (
                select count(distinct d.received_date) from {{ ref('int_usage_events') }} as d
                where not d.bot and d.source_kind = e.source_kind and d.source is not distinct from e.source
                    and d.received_date between e.week + 6 - ({{ var('usage_window_days') }} - 1) and e.week + 6
            ) >= {{ var('usage_min_days') }} then e.source
            else '(rare)'
        end
    end as facet_value
    from {{ ref('int_usage_events') }} as e
    inner join {{ ref('int_usage_event_places') }} as p on p.event_id = e.event_id
    cross join unnest(['surface', 'device', 'origin', 'process', 'in_stock', 'sort', 'source']) as f(facet)
    where not e.bot and case f.facet
            when 'surface' then true
            when 'device' then true
            when 'source' then e.source_kind is not null
            else e.event in ('search', 'filter_state')
        end
    group by all
)

{# The queries, a rule each. #}
{%- for mart in (places, facets) %}
-- a city that {{ mart.identifier }} names
select 'city' as rule, m.week, coalesce(max(c.population), 0) as population,
    count(distinct e.received_date) as days, count(distinct e.event_id) filter (where e.week = m.week) as events
from {{ mart }} as m
left join {{ ref('stg_geo_cities') }} as c
    on c.country = m.country and c.region = m.region and c.city = lower(m.city)
left join {{ ref('int_usage_events') }} as e
    on not e.bot and e.country = m.country and e.region = m.region and e.city = m.city
    and e.received_date between m.week + 6 - ({{ var('usage_window_days') }} - 1) and m.week + 6
where m.city not like 'other%' and m.city <> 'unknown'
group by m.week, m.country, m.region, m.city
having population < {{ var('city_min_population') }}
    or days < {{ var('city_min_days') }}
    or events < {{ var('city_min_week_events') }}
union all by name
{%- endfor %}
-- the week's own totals, which other marts publish: one place's, or small
select 'week by place' as rule, l.week, l.events
from (select week, count(*) as places, sum(events) as events from {{ places }} group by week) as l
left join (
    select week, sum(page_views) as page_views from {{ ref('mart_usage_page_views_weekly') }} group by week
) as t on t.week = l.week
where l.places = 1 or coalesce(t.page_views, 0) < {{ cell }} or l.events - coalesce(t.page_views, 0) < {{ cell }}
union all by name
select 'page views' as rule, week, events
from {{ places }}
where page_views < {{ cell }} or events - page_views < {{ cell }}
    or (page_views is not null and events < {{ split }})
union all by name
select 'page views held back in part' as rule, week, count(*) as events
from {{ places }}
where events >= {{ split }}
group by week
having count(page_views) not in (0, count(*))
union all by name
-- the small places' page views together: the week's total less the places shown
select 'page views left over' as rule, l.week, l.events
from (
    select week, coalesce(sum(page_views), 0) as shown, count(*) filter (where page_views is null) as places,
        coalesce(sum(events) filter (where page_views is null), 0) as events
    from {{ places }}
    group by week
    having count(page_views) > 0
) as l
inner join (
    select week, sum(page_views) as page_views from {{ ref('mart_usage_page_views_weekly') }} group by week
) as t on t.week = l.week
where l.places = 1 or (l.places > 1 and (
    t.page_views - l.shown < {{ cell }} or l.events - (t.page_views - l.shown) < {{ cell }}))
union all by name
select 'cell' as rule, week, events
from {{ facets }}
where events < {{ cell }}
union all by name
select 'facet of a small place' as rule, f.week, f.events
from {{ facets }} as f
left join {{ places }} as l
    on l.week = f.week and l.country = f.country and l.region = f.region and l.city = f.city
where l.events is null or l.events < {{ split }}
union all by name
-- a value (or '(other)') that some large place of the week shows and another doesn't
select 'facet held back in part' as rule, f.week, f.places as events
from (select week, facet, facet_value, count(*) as places from {{ facets }} group by week, facet, facet_value) as f
inner join (
    select week, count(*) as places from {{ places }} where events >= {{ split }} group by week
) as l on l.week = f.week
where f.places <> l.places
union all by name
select 'cell not as counted' as rule, m.week, m.events
from {{ facets }} as m
left join counted as c
    on c.week = m.week and c.country = m.country and c.region = m.region and c.city = m.city and c.facet = m.facet
    and c.facet_value = m.facet_value
where m.facet_value <> '(other)' and c.events is distinct from m.events
union all by name
-- a facet's events at a place less the cells shown there
select 'facet not whole' as rule, c.week, sum(c.events) as events
from counted as c
semi join {{ facets }} as m
    on m.week = c.week and m.country = c.country and m.region = c.region and m.city = c.city and m.facet = c.facet
group by c.week, c.country, c.region, c.city, c.facet
having sum(c.events) <> (
    select sum(s.events) from {{ facets }} as s
    where s.week = c.week and s.country = c.country and s.region = c.region and s.city = c.city and s.facet = c.facet
)
union all by name
-- '(other)' as one value, or a value in it with a larger total than one that is named
select 'names out of turn' as rule, c.week, sum(c.events) as events
from counted as c
semi join {{ facets }} as m on m.week = c.week and m.facet = c.facet
left join (select distinct week, facet, facet_value from {{ facets }}) as n
    on n.week = c.week and n.facet = c.facet and n.facet_value = c.facet_value
group by c.week, c.facet, c.facet_value, n.facet_value
qualify n.facet_value is null and (
    count(*) filter (where n.facet_value is null) over (partition by c.week, c.facet) = 1
    or sum(c.events) > min(sum(c.events)) filter (where n.facet_value is not null) over (partition by c.week, c.facet)
)
union all by name
-- the small places' cells together: a value's total, or '(other)''s, less the places shown
select 'facet left over' as rule, c.week, sum(c.events) as events
from counted as c
semi join {{ facets }} as m on m.week = c.week and m.facet = c.facet
anti join {{ facets }} as s
    on s.week = c.week and s.country = c.country and s.region = c.region and s.city = c.city and s.facet = c.facet
left join (select distinct week, facet, facet_value from {{ facets }}) as n
    on n.week = c.week and n.facet = c.facet and n.facet_value = c.facet_value
group by c.week, c.facet, coalesce(n.facet_value, '(other)')
having sum(c.events) < {{ cell }}
union all by name
select 'facet with one small place' as rule, l.week, sum(l.events) as events
from {{ places }} as l
semi join {{ facets }} as f on f.week = l.week
where l.events < {{ split }}
group by l.week
having count(*) = 1
