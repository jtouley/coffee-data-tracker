-- An error: the owner asked for it (2026-12-20) once it was measured. No disagreement in any of the 9 builds the
-- lake held then (releases of runs 2026-11-02 to 2026-12-14, 0 of 3,034,323 price events), so it has no false alarm
-- to measure, and a failure is a bug: a price event's roaster_id comes from the same snapshot as its coffee_id
-- (roaster_id:product_id), so the two disagree only if one is remapped without the other.
-- One row per public price event's coffee whose event roaster_id isn't its public_coffee row's.
select e.coffee_id, e.roaster_id as event_roaster_id, c.roaster_id as coffee_roaster_id
from {{ ref('public_price_event') }} e join {{ ref('public_coffee') }} c using (coffee_id)
where e.roaster_id <> c.roaster_id
group by all
