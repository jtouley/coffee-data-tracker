{%- set compared = var('compared_columns')['public_market_weekly'] %}
-- One row per market cell this build's public_market_weekly adds, removes or changes, with the reason (release_changes
-- says what each means).
select
    p.origin_country, p.process, 'removed' as change,
    case when q.contents is null then 'no_coffees_left' else 'unexplained' end as reason
from {{ ref('rpt_previous_cells') }} as p
left join {{ ref('rpt_cell_coffees') }} as q
    on q.side = 'current' and q.origin_country = p.origin_country and q.market_process = p.process
where not exists (
        select 1 from {{ ref('public_market_weekly') }} as c
        where c.origin_country = p.origin_country and c.process = p.process
    )
union all by name
select
    c.origin_country, c.process, 'added' as change,
    case when q.contents is null then 'new_cell' else 'unexplained' end as reason
from {{ ref('public_market_weekly') }} as c
left join {{ ref('rpt_cell_coffees') }} as q
    on q.side = 'previous' and q.origin_country = c.origin_country and q.market_process = c.process
where not exists (
        select 1 from {{ ref('rpt_previous_cells') }} as p
        where p.origin_country = c.origin_country and p.process = c.process
    )
union all by name
select
    c.origin_country, c.process, 'changed' as change,
    case when qp.contents is distinct from qc.contents then 'coffees_changed' else 'unexplained' end as reason
from {{ ref('rpt_previous_cells') }} as p
inner join {{ ref('public_market_weekly') }} as c
    on c.origin_country = p.origin_country and c.process = p.process
left join {{ ref('rpt_cell_coffees') }} as qp
    on qp.side = 'previous' and qp.origin_country = c.origin_country and qp.market_process = c.process
left join {{ ref('rpt_cell_coffees') }} as qc
    on qc.side = 'current' and qc.origin_country = c.origin_country and qc.market_process = c.process
where {{ row_hash('p', compared) }} <> {{ row_hash('c', compared) }}
