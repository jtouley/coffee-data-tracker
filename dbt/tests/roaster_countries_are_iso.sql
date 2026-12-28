-- Every roaster's country (int_registry.country: the seed's hand-checked ISO 3166-1 alpha-2 code, else US) is an
-- ISO 3166-1 alpha-2 code (config/seeds/iso_3166_1.csv). public_roaster keeps the US ones only (is_publishable,
-- int_registry_picked), so a country spelled another way (USA, United States, us) would drop a US roaster out of the
-- public tables, or let a store outside the US in. dim_roaster is checked: the public tables carry no country column.
-- One row per roaster.
select roaster_id, country
from {{ ref('dim_roaster') }}
where country is null or country not in (select alpha2 from {{ ref('iso_3166_1') }})
