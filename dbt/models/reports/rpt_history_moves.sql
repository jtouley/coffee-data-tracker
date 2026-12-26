-- One row per coffee both releases have whose history moved: first_seen, or weeks_listed by other than the runs since
-- the previous release in which the coffee was seen (its weekly advance). That is an earlier version's classification
-- flipping.
with advance as (
    -- the runs since then that saw it as coffee (dim_coffee counts the same records)
    select s.coffee_id, count(*) as runs
    from {{ ref('int_snapshots') }} as s
    inner join {{ ref('dec_product_versions') }} as d on d.coffee_id = s.coffee_id and d.input_hash = s.input_hash
    inner join {{ ref('dec_previous_release') }} as r on s.run_date > r.run_date
    where d.is_coffee
    group by s.coffee_id
)
select p.coffee_id
from {{ ref('rpt_previous_coffees') }} as p
inner join {{ ref('public_coffee') }} as c on c.coffee_id = p.coffee_id
left join advance as a on a.coffee_id = p.coffee_id
where p.first_seen <> c.first_seen or c.weeks_listed - p.weeks_listed <> coalesce(a.runs, 0)
