-- A US roaster's state, as public_roaster.state and public_coffee.roaster_state publish it, is null or a two-letter
-- USPS code (config/seeds/usps_states.csv: the 50 states, DC and the five inhabited territories). The contract calls
-- both columns a US state code, and the site's State filter knows only those codes: a roaster under any other value
-- (Overture's ISO 3166-2 US-MI, before int_registry normalized it with macro usps_state) drops out of its state's
-- count. One row per table, roaster and value. A roaster's country is dim_roaster's (the public tables keep US
-- roasters only; one missing from dim_roaster is read as in the US, so it is checked).
with usps as (select code from {{ ref('usps_states') }}),
outside_us as (
    select roaster_id from {{ ref('dim_roaster') }} where coalesce(country, 'US') <> 'US'
),
published as (
    select 'public_roaster' as public_table, roaster_id, state as value from {{ ref('public_roaster') }}
    union
    select 'public_coffee', roaster_id, roaster_state from {{ ref('public_coffee') }}
)
select public_table, roaster_id, value
from published
where value is not null
  and roaster_id not in (select roaster_id from outside_us)
  and (not regexp_full_match(value, '^[A-Z]{2}$') or value not in (select code from usps))
