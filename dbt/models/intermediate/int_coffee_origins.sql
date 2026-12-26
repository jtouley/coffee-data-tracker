-- One row per product that names an origin: the origin as ISO 3166-1 (int_origin_country). The short name and code are
-- null when the captured value isn't one country (a blend's list, a continent, an unmapped spelling). A sub-national
-- place the spelling names (Hawaii) fills origin_region when the extraction gave none.
select
    a.coffee_id, iso.iso_short_name as origin_country, iso.alpha2 as origin_country_code,
    iso.display_name as origin_country_display, coalesce(a.origin_region, iso.region) as origin_region
from {{ ref('int_coffee_attributes') }} as a
left join {{ ref('int_origin_country') }} as iso on iso.raw_value = a.origin_country_raw
where a.origin_country_raw is not null or a.origin_region is not null
