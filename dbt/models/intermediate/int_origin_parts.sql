-- One row per part of an origin spelling the origin_country_iso seed doesn't have as a whole, so perhaps a list
-- ("Colombia, Ethiopia", "Colombia & Peru", "Colombia/Costa Rica", "Central America And Indonesia", "Kenya, Hawaii
-- (Usa)"): split on , & / ( ) and the word "and". "Trinidad and Tobago" is in the seed, one country, never split.
select s.raw_value, t.piece.part_no, lower(trim(t.piece.part)) as spelling_key
from {{ ref('int_origin_spellings') }} as s
cross join unnest(list_transform(
    regexp_split_to_array(s.raw_value, '(?i)\s*(?:,|&|/|\(|\)|\band\b)\s*'),
    lambda part, part_no: {'part': part, 'part_no': part_no}
)) as t (piece)
where trim(t.piece.part) <> ''
    and not exists (
        select 1 from {{ ref('origin_country_iso') }} as i where lower(trim(i.raw_value)) = s.spelling_key
    )
