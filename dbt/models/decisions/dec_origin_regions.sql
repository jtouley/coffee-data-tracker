-- One row per origin country and region (macro origin_region_key: spellings that differ in case, spacing, hyphens or
-- accents are one region), with the spelling shown for it: "Sul De Minas" and "Sul-de-Minas" show as "Sul de Minas".
-- It is the one with the most accented (non-ASCII) letters, since an accent is information an unaccented form lost
-- (Tarrazú, not Tarrazu), so a form once seen keeps winning; then the one most of the coffees carry; then the one
-- whose words are capitalised as a place name is (macro origin_region_miscapitalised: particles such as de and la in
-- lower case after the first word); then the one with fewer capitals; then the first in byte order.
-- Never across countries: a coffee with no country groups only with others that have none.
select origin_country as region_country, region_key, origin_region as region_shown
from {{ ref('dec_origin_region_spellings') }}
qualify row_number() over (
        partition by origin_country, region_key
        order by
            length(regexp_replace(origin_region, '[\x00-\x7F]', '', 'g')) desc, coffees desc,
            {{ origin_region_miscapitalised('origin_region') }},
            length(regexp_replace(origin_region, '[^\p{Lu}]', '', 'g')), origin_region asc
    ) = 1
