-- One row per part of an origin spelling the origin_country_iso seed doesn't have as a whole, so perhaps a list
-- ("Colombia, Ethiopia", "Colombia & Peru", "Colombia/Costa Rica", "Central America And Indonesia", "Kenya, Hawaii
-- (Usa)"): split on , & / ( ) and the word "and". "Trinidad and Tobago" is in the seed, one country, never split.
with lists as (
    select s.raw_value, regexp_split_to_array(s.raw_value, '(?i)\s*(?:,|&|/|\(|\)|\band\b)\s*') as parts
    from {{ ref('int_origin_spellings') }} as s
    where not exists (
            select 1 from {{ ref('origin_country_iso') }} as i where lower(trim(i.raw_value)) = s.spelling_key
        )
)
select l.raw_value, n.part_no, lower(trim(l.parts[n.part_no])) as spelling_key
from lists as l
cross join unnest(range(1, len(l.parts) + 1)) as n (part_no)
where trim(l.parts[n.part_no]) <> ''
