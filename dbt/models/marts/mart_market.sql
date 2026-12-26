-- The specialty market by origin x process, for the current catalog (listed, not the roasters' archived back
-- catalog): breadth, price and flavor language.
with c as (
    select * from {{ ref('dim_coffee') }}
    -- US roasters only, as the public tables: the market is the US one
    where is_single_origin and not is_chain and roaster_country = 'US'
),
notes as (
    select origin_country, note, count(*) as n
    from (select origin_country, unnest(tasting_notes) as note from c)
    group by origin_country, note
    qualify row_number() over (partition by origin_country order by n desc, note) <= 5
)
select
    c.origin_country, {{ market_process('c.process') }} as process,
    {{ market_measures('c') }},
    (select list(note order by n desc, note) from notes n where n.origin_country = c.origin_country) as top_notes_for_origin,
    {{ release_columns() }}
from c
group by all
order by coffees desc
