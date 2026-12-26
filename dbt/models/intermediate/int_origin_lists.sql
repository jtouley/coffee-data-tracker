-- One row per origin spelling read part by part (int_origin_parts), each part looked up in the origin_country_iso seed.
-- kind: unmapped with fewer than two parts or a part the seed doesn't know; country when every part is a country and
-- all are the same one ("Hawaii, Usa"), with its codes and the parts' sub-national regions; else multiple. Several
-- origins, or a country beside a region or an ambiguous place, are a blend or a multi-origin offer (extract.py's rule
-- for a title naming several countries), never one country.
select
    p.raw_value,
    case
        when count(*) < 2 or count(*) filter (where i.kind is null) > 0 then 'unmapped'
        when count(distinct i.alpha2) = 1 and count(*) filter (where i.kind <> 'country') = 0 then 'country'
        else 'multiple'
    end as list_kind,
    -- one country's parts agree on these, so min takes their one value
    case when list_kind = 'country' then min(i.alpha2) end as alpha2,
    case when list_kind = 'country' then min(i.alpha3) end as alpha3,
    case when list_kind = 'country' then min(i.iso_short_name) end as iso_short_name,
    case when list_kind = 'country' then string_agg(distinct i.region, ', ' order by i.region) end as region
from {{ ref('int_origin_parts') }} as p
left join {{ ref('origin_country_iso') }} as i on lower(trim(i.raw_value)) = p.spelling_key
group by p.raw_value
