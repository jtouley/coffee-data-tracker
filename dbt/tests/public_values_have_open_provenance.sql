-- Field-level provenance (#90): every registry value a public table publishes (a roaster's name, city and state, in
-- public_roaster and again in public_coffee) is one an open source gave for that roaster: a lake registry record from
-- Overture, the curated seed or a manual add (stg_registry_records.is_open_source), or the seed list when its
-- sources are open. A value only OpenStreetMap (ODbL) gave, or any other source, fails the build, one row per
-- table, roaster and field. public_roaster's own filter keeps out roasters known only from OpenStreetMap; this holds
-- the line for each value of the roasters it lets in. Checked against the records themselves, not int_registry's
-- pick, so a change to the pick can't pass by agreeing with itself.
-- int_open_records holds what the open sources gave, and ops_published_roasters what the public tables publish, each
-- city and state as the value it has to have been given as (contracts/models/check-steps.odcs.yaml).
with open_values as (
    unpivot {{ ref('int_open_records') }} on name, city, state into name field value value
),
-- unpivot drops nulls: a value nobody published needs no source
published as (
    unpivot {{ ref('ops_published_roasters') }} on name, city, state into name field value value
)
select p.public_table, p.roaster_id, p.field
from published p
where not exists (
    select 1 from open_values o
    where o.roaster_id = p.roaster_id and o.field = p.field and o.value = p.value
)
