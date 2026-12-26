-- The specialty market by origin x process, for the current catalog (listed, not the roasters' archived back
-- catalog): breadth, price and flavor language. US roasters only, as the public tables (dim_coffee.is_us_market).
with note_counts as (
    -- how many of an origin's coffees name each note, whatever their process
    select c.origin_country, t.note, count(*) as coffees
    from {{ ref('dim_coffee') }} as c
    cross join unnest(c.tasting_notes) as t (note)
    where c.is_us_market
    group by c.origin_country, t.note
)
select
    c.origin_country, {{ market_process('c.process') }} as process,
    {{ market_measures('c') }},
    (
        select list(n.note order by n.coffees desc, n.note asc)[1:5]
        from note_counts as n
        where n.origin_country = c.origin_country
    ) as top_notes_for_origin,
    {{ release_columns() }}
from {{ ref('dim_coffee') }} as c
where c.is_us_market
group by c.origin_country, {{ market_process('c.process') }}
