-- A published city (public_roaster.city; the site's labels and city search read it) is null or cleaned text: no
-- leading or trailing whitespace, no run of spaces, and no trailing state ("Detroit, MI", "Detroit MI"), which
-- int_registry's clean_cities strips (macros/clean_city.sql). One row per roaster.
select roaster_id, city
from {{ ref('public_roaster') }}
where city is not null
  and (city <> trim(city) or city = '' or regexp_matches(city, '\s\s')
       or regexp_matches(city, '(,\s*|\s)[A-Z]{2}\.?$'))
