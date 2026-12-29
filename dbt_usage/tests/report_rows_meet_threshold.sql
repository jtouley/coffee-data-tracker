-- Every query, place, filter combination, source, campaign tag and click context a mart shows met its threshold
-- (design section 3): usage_min_days distinct days in the window ending with the week (usage_min_days_unknown_word
-- for a query with a word outside the vocabulary). Recomputed here from int_usage_events, independently of the marts'
-- own SQL: one query per report, each from the mart's rows to the events that carry the value. Returns one row per
-- shown value that didn't.
{{ config(severity='error') }}
{%- set known = var('usage_min_days') %}
{%- set unknown = var('usage_min_days_unknown_word') %}
{%- set in_window -%}
not e.bot and e.received_date between m.week + 6 - ({{ var('usage_window_days') }} - 1) and m.week + 6
{%- endset %}
select 'search_terms' as report, m.week, count(distinct e.received_date) as days,
    case when bool_and(e.query_words_known) then {{ known }} else {{ unknown }} end as need
from {{ ref('mart_usage_search_terms_weekly') }} as m
left join {{ ref('int_usage_events') }} as e
    on {{ in_window }} and e.event = 'search' and e.query_norm = m.query
where m.query <> '(rare)'
group by m.week, m.query
having days < need
union all by name
select 'places' as report, m.week, count(distinct e.received_date) as days, {{ known }} as need
from {{ ref('mart_usage_places_weekly') }} as m
left join {{ ref('int_usage_events') }} as e
    on {{ in_window }} and e.event = 'search'
    and list_contains(
        list_transform(case when m.place_type = 'city' then e.cities else e.states end, lambda x: lower(trim(x))), m.place)
where m.place <> '(rare)'
group by m.week, m.place_type, m.place
having days < need
union all by name
select 'filter_combos' as report, m.week, count(distinct e.received_date) as days, {{ known }} as need
from {{ ref('mart_usage_filter_combos_weekly') }} as m
left join {{ ref('int_usage_events') }} as e
    on {{ in_window }} and e.event in ('search', 'filter_state')
    and coalesce(e.origin, 'any') = m.origin and coalesce(e.process, 'any') = m.process
    and coalesce(e.state, 'any') = m.state and case when e.in_stock then 'yes' else 'any' end = m.in_stock
    and coalesce(e.sort, 'default') = m.sort
where m.origin <> '(rare)'
group by m.week, m.origin, m.process, m.state, m.in_stock, m.sort
having days < need
union all by name
select 'sources' as report, m.week, count(distinct e.received_date) as days, {{ known }} as need
from {{ ref('mart_usage_sources_weekly') }} as m
left join {{ ref('int_usage_events') }} as e
    on {{ in_window }} and e.source_kind = m.source_kind and e.source = m.source
    and (m.utm_medium = '(rare)' or coalesce(e.utm_medium, 'none') = m.utm_medium)
    and (m.utm_campaign = '(rare)' or coalesce(e.utm_campaign, 'none') = m.utm_campaign)
where m.source <> '(rare)'
group by m.week, m.source_kind, m.source, m.utm_medium, m.utm_campaign
having days < need
union all by name
select 'click_context' as report, m.week, count(distinct e.received_date) as days,
    case when m.context_kind <> 'query' or coalesce(bool_and(e.query_words_known), true)
        then {{ known }} else {{ unknown }} end as need
from {{ ref('mart_click_context_weekly') }} as m
left join {{ ref('int_usage_events') }} as e
    on {{ in_window }} and e.event = 'click_out' and e.roaster_id = m.roaster_id
    and case m.context_kind
        when 'query' then e.query_norm = m.context_value
        when 'searched_city' then list_contains(list_transform(e.cities, lambda x: lower(trim(x))), m.context_value)
        when 'searched_state' then list_contains(list_transform(e.states, lambda x: lower(trim(x))), m.context_value)
        else concat('origin=', coalesce(e.origin, 'any'), '; process=', coalesce(e.process, 'any'), '; state=',
                    coalesce(e.state, 'any'), '; in_stock=', case when e.in_stock then 'yes' else 'any' end, '; sort=',
                    coalesce(e.sort, 'default')) = m.context_value
    end
where m.context_value <> '(rare)'
group by m.week, m.roaster_id, m.context_kind, m.context_value
having days < need
union all by name
-- the source a roaster's clicks or a city's facet cell is shown with: the same days as the sources mart
select 'roaster_clicks.source' as report, m.week, count(distinct e.received_date) as days, {{ known }} as need
from {{ ref('mart_roaster_clicks_weekly') }} as m
left join {{ ref('int_usage_events') }} as e on {{ in_window }} and e.source = m.source
where m.source not in ('(rare)', 'not recorded')
group by m.week, m.source
having days < need
union all by name
select 'city_facets.source' as report, m.week, count(distinct e.received_date) as days, {{ known }} as need
from {{ ref('mart_usage_city_facets_weekly') }} as m
left join {{ ref('int_usage_events') }} as e on {{ in_window }} and e.source = m.facet_value
where m.facet = 'source' and m.facet_value not in ('(rare)', '(other)')
group by m.week, m.facet_value
having days < need
