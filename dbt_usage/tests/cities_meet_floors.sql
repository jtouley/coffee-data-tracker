-- Every city a mart names met the city floors (design section 5): city_min_population people in the pinned GeoNames
-- file, events on city_min_days distinct days in the window and city_min_week_events in the week; every city x facet
-- cell holds city_cell_min_events events; and no hidden cell can be worked out by subtraction: for each place, week
-- and facet shown, the events not shown (its total, recomputed from int_usage_events, less the cells shown) are 0 or
-- at least city_cell_min_events, and so is a place's events less its page views.
-- Across places, against the totals other marts publish: no week has exactly one place's page views held back (the
-- week's total less the places shown would be that place's), no week and facet has exactly one place's facet held
-- back, and '(other)' holds the same values at every place (a value named at one place is named wherever it occurs),
-- so a facet value's published total less the cells shown is never one place's cell.
-- Recomputed from int_usage_events, int_usage_event_places and the geo tables, not the marts' SQL: one query per rule.
-- Returns one row per breach.
{{ config(severity='error') }}
{%- set cell = var('city_cell_min_events') %}
{%- set placed %}
inner join {{ ref('int_usage_event_places') }} as p on p.event_id = e.event_id
{%- endset %}
{#- Which facets an event has a cell in: all have a surface and a device, one that carries a source has that, and the
    results (search, filter_state) have the filters'. #}
{%- set in_facet -%}
not e.bot and case f.facet
        when 'surface' then true
        when 'device' then true
        when 'source' then e.source_kind is not null
        else e.event in ('search', 'filter_state')
    end
{%- endset %}
{# The queries, a rule each. #}
{%- for mart in ('mart_usage_locations_weekly', 'mart_usage_city_facets_weekly') %}
-- a city that {{ mart }} names
select 'city' as rule, m.week, coalesce(max(c.population), 0) as population,
    count(distinct e.received_date) as days, count(distinct e.event_id) filter (where e.week = m.week) as events
from {{ ref(mart) }} as m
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
select 'cell' as rule, week, events
from {{ ref('mart_usage_city_facets_weekly') }}
where events < {{ cell }}
union all by name
-- a facet's events at a place less the cells shown there
select 'hidden by subtraction' as rule, f.week, count(*) - f.shown as events
from (
    select week, country, region, city, facet, sum(events) as shown
    from {{ ref('mart_usage_city_facets_weekly') }}
    group by week, country, region, city, facet
) as f
inner join {{ ref('int_usage_events') }} as e on e.week = f.week and {{ in_facet }}{{ placed }}
    and p.country = f.country and p.region = f.region and p.city = f.city
group by f.week, f.country, f.region, f.city, f.facet, f.shown
having count(*) - f.shown between 1 and {{ cell }} - 1
union all by name
select 'page views' as rule, week, events
from {{ ref('mart_usage_locations_weekly') }}
where page_views < {{ cell }} or events - page_views < {{ cell }}
union all by name
-- one place's page views held back: the week's total less the places shown gives them
select 'page views held back alone' as rule, l.week, sum(t.page_views) - l.shown as events
from (
    select week, coalesce(sum(page_views), 0) as shown
    from {{ ref('mart_usage_locations_weekly') }}
    group by week
    having count(*) filter (where page_views is null) = 1 and count(*) > 1
) as l
inner join {{ ref('mart_usage_page_views_weekly') }} as t on t.week = l.week
group by l.week, l.shown
union all by name
-- one place's facet held back, of the places that have events in it
select 'facet held back alone' as rule, e.week,
    count(distinct {'country': p.country, 'region': p.region, 'city': p.city}) as places
from {{ ref('int_usage_events') }} as e{{ placed }}
inner join (values ('surface'), ('device'), ('origin'), ('process'), ('in_stock'), ('sort'), ('source')) as f(facet)
    on {{ in_facet }}
left join {{ ref('mart_usage_city_facets_weekly') }} as m
    on m.week = e.week and m.country = p.country and m.region = p.region and m.city = p.city and m.facet = f.facet
group by e.week, f.facet
having places > 1
    and places - count(distinct {'country': p.country, 'region': p.region, 'city': p.city})
        filter (where m.week is not null) = 1
{%- for facets in (['surface', 'device', 'origin', 'process', 'in_stock', 'sort'], ['source']) %}
union all by name
-- a value of {{ facets | join(', ') }} that another place names, in a facet shown here, and not named here
select '(other) differs by place' as rule, e.week, count(*) as events
from (
    select distinct week, facet, facet_value from {{ ref('mart_usage_city_facets_weekly') }}
    where facet_value <> '(other)' and facet in ('{{ facets | join("', '") }}')
) as f
inner join {{ ref('int_usage_events') }} as e on e.week = f.week and {{ in_facet }}{{ placed }}
semi join {{ ref('mart_usage_city_facets_weekly') }} as s
    on s.week = f.week and s.country = p.country and s.region = p.region and s.city = p.city and s.facet = f.facet
anti join {{ ref('mart_usage_city_facets_weekly') }} as m
    on m.week = f.week and m.country = p.country and m.region = p.region and m.city = p.city and m.facet = f.facet
    and m.facet_value = f.facet_value
{%- if facets == ['source'] %}
where f.facet_value = case
    when (
        select count(distinct d.received_date) from {{ ref('int_usage_events') }} as d
        where not d.bot and d.source_kind = e.source_kind and d.source is not distinct from e.source
            and d.received_date between e.week + 6 - ({{ var('usage_window_days') }} - 1) and e.week + 6
    ) >= {{ var('usage_min_days') }} then e.source
    else '(rare)'
end
{%- else %}
where f.facet_value = case f.facet
    when 'surface' then coalesce(e.surface, 'unknown')
    when 'device' then coalesce(e.device, 'unknown')
    when 'origin' then coalesce(e.origin, 'any')
    when 'process' then coalesce(e.process, 'any')
    when 'in_stock' then case when e.in_stock then 'yes' else 'any' end
    else coalesce(e.sort, 'default')
end
{%- endif %}
group by f.week, e.week, p.country, p.region, p.city, f.facet, f.facet_value
{%- endfor %}
