-- One row per product with a tasting note the flavor wheel knows (the flavor_lexicon seed): its notes' categories.
select a.coffee_id, list(distinct f.category order by f.category) as flavor_categories
from {{ ref('int_coffee_attributes') }} as a
cross join unnest(a.tasting_notes) as t (note)
inner join {{ ref('flavor_lexicon') }} as f on f.note = t.note
group by a.coffee_id
