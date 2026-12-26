-- Field-level provenance (#90): every registry value a public table publishes (a roaster's name, city and state, in
-- public_roaster and again in public_coffee) is one an open source gave for that roaster: a lake registry record from
-- Overture, the curated seed or a manual add (stg_registry_records.is_open_source), or the seed list when its
-- sources are open. A value only OpenStreetMap (ODbL) gave, or any other source, fails the build, one row per
-- table, roaster and field. public_roaster's own filter keeps out roasters known only from OpenStreetMap; this holds
-- the line for each value of the roasters it lets in. Checked against the records themselves, not int_registry's
-- pick, so a change to the pick can't pass by agreeing with itself.
with open_records as (
    select roaster_id, name, city, state from {{ ref('stg_registry_records') }} where is_open_source
    union all
    select roaster_id, name, city, state from {{ ref('stg_roaster_seed') }} where is_open_source
),
open_values as (
    unpivot open_records on name, city, state into name field value value
),
-- int_registry cleans the city and state it picks before they are served (int_city_tidied, int_city_exact and macro usps_state: "Saint
-- Louis" is published as St. Louis, Overture's US-MI as MI), so a published value that is int_registry's cleaned
-- one is checked as the value it was cleaned from (city_raw, state_raw): a format of an open value, from the public
-- domain Census Gazetteer at most, is still that value. Any other published value is checked as it is.
cleaned as (select roaster_id, city, city_raw, state, state_raw from {{ ref('int_registry') }}),
published_as_served as (
    select 'public_roaster' as public_table, roaster_id, roaster_name as name, city, state
    from {{ ref('public_roaster') }}
    union all
    select distinct 'public_coffee', roaster_id, roaster_name, null, roaster_state from {{ ref('public_coffee') }}
),
published_roaster as (
    select p.public_table, p.roaster_id, p.name,
           case when p.city is not distinct from c.city then c.city_raw else p.city end as city,
           case when p.state is not distinct from c.state then c.state_raw else p.state end as state
    from published_as_served p left join cleaned c using (roaster_id)
),
-- unpivot drops nulls: a value nobody published needs no source
published as (
    unpivot published_roaster on name, city, state into name field value value
)
select p.public_table, p.roaster_id, p.field
from published p
where not exists (
    select 1 from open_values o
    where o.roaster_id = p.roaster_id and o.field = p.field and o.value = p.value
)
