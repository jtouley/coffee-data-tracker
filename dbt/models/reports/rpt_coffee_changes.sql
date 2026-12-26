{#- weeks_listed and last_seen advance every week by design: rpt_history_moves reads them, the comparison doesn't. #}
{%- set compared = var('compared_columns')['public_coffee'] | reject('in', ['weeks_listed', 'last_seen']) | list %}
-- One row per coffee this build's public_coffee adds, removes or changes (release_changes, which says what each reason
-- means).
with latest as (
    select l.coffee_id, d.is_coffee, d.decision, l.first_record
    from {{ ref('int_latest_records') }} as l
    inner join {{ ref('dec_product_versions') }} as d on d.coffee_id = l.coffee_id and d.input_hash = l.input_hash
)
select
    p.coffee_id, 'removed' as change,
    case
        when not exists (select 1 from {{ ref('public_roaster') }} as r where r.roaster_id = p.roaster_id)
            then 'roaster_left'
        when l.decision = 'exclude' then 'decision:exclude'
        when not l.is_coffee then 'reclassified'
        else 'unexplained'
    end as reason
from {{ ref('rpt_previous_coffees') }} as p
left join latest as l on l.coffee_id = p.coffee_id
where not exists (select 1 from {{ ref('public_coffee') }} as c where c.coffee_id = p.coffee_id)
union all by name
select
    c.coffee_id, 'added' as change,
    case
        when c.first_seen > b.run_date then 'new'
        when not exists (select 1 from {{ ref('rpt_previous_roasters') }} as r where r.roaster_id = c.roaster_id)
            then 'roaster_joined'
        when l.decision = 'include' then 'decision:include'
        when l.first_record <= b.run_date then 'reclassified'
        else 'unexplained'
    end as reason
from {{ ref('public_coffee') }} as c
cross join {{ ref('dec_previous_release') }} as b
left join latest as l on l.coffee_id = c.coffee_id
where not exists (select 1 from {{ ref('rpt_previous_coffees') }} as p where p.coffee_id = c.coffee_id)
union all by name
select
    c.coffee_id, 'changed' as change,
    case
        when p.is_listed and not c.is_listed then 'delisted'
        when not p.is_listed and c.is_listed then 'relisted'
        when m.coffee_id is not null then 'history_changed'
        else 'attributes_changed'
    end as reason
from {{ ref('rpt_previous_coffees') }} as p
inner join {{ ref('public_coffee') }} as c on c.coffee_id = p.coffee_id
left join {{ ref('rpt_history_moves') }} as m on m.coffee_id = c.coffee_id
where {{ row_hash('p', compared) }} <> {{ row_hash('c', compared) }} or m.coffee_id is not null
