{%- set compared = var('compared_columns')['public_roaster'] %}
-- One row per roaster this build's public_roaster adds, removes or changes, with the reason (release_changes says what
-- each means).
select
    p.roaster_id, 'removed' as change,
    case
        -- alias first: dim_coffee leaves an alias's coffees out, so no_coffee_left would hide a merge
        when d.roaster_id <> d.canonical_roaster_id then 'alias'
        when not exists (select 1 from {{ ref('dim_coffee') }} as c where c.roaster_id = p.roaster_id)
            then 'no_coffee_left'
        when d.opted_out then 'opted_out'
        when not {{ is_open_source('d.sources') }} then 'source'
        when d.country is distinct from 'US' then 'outside_us'
        when d.is_chain then 'chain'
        else 'unexplained'
    end as reason
from {{ ref('rpt_previous_roasters') }} as p
left join {{ ref('dim_roaster') }} as d on d.roaster_id = p.roaster_id
where not exists (select 1 from {{ ref('public_roaster') }} as c where c.roaster_id = p.roaster_id)
union all by name
select
    c.roaster_id, 'added' as change,
    case
        when exists (
                select 1
                from {{ ref('rpt_coffee_changes') }} as x
                inner join {{ ref('public_coffee') }} as y on y.coffee_id = x.coffee_id
                where x.change = 'added' and y.roaster_id = c.roaster_id
            ) then 'first_coffee'
        else 'unexplained'
    end as reason
from {{ ref('public_roaster') }} as c
where not exists (select 1 from {{ ref('rpt_previous_roasters') }} as p where p.roaster_id = c.roaster_id)
union all by name
select c.roaster_id, 'changed' as change, 'values_changed' as reason
from {{ ref('rpt_previous_roasters') }} as p
inner join {{ ref('public_roaster') }} as c on c.roaster_id = p.roaster_id
where {{ row_hash('p', compared) }} <> {{ row_hash('c', compared) }}
