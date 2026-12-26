-- One row per price event this build's public_price_event adds or removes (rpt_event_moves), with the reason
-- (release_changes says what each means).
select
    e.coffee_id, e.variant_id, e.run_date, e.event, e.change,
    case
        when e.change = 'removed' and c.coffee_id is null then 'coffee_left'
        when e.change = 'added' and p.coffee_id is null then 'coffee_joined'
        when e.change = 'added' and e.run_date > r.run_date then 'new_run'
        when m.coffee_id is not null then 'history_changed'
        else 'unexplained'
    end as reason
from {{ ref('rpt_event_moves') }} as e
cross join {{ ref('dec_previous_release') }} as r
left join {{ ref('public_coffee') }} as c on c.coffee_id = e.coffee_id
left join {{ ref('rpt_previous_coffees') }} as p on p.coffee_id = e.coffee_id
left join {{ ref('rpt_history_moves') }} as m on m.coffee_id = e.coffee_id
