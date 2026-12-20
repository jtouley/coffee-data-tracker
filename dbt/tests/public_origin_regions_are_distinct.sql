-- Fails the build: within one origin country (a coffee with no country counts as its own), public_coffee shows each
-- origin region in one spelling. Two that differ only in case, spacing, hyphens or accents (macro origin_region_key:
-- "Sul de Minas" and "Sul De Minas", "Tarrazu" and "Tarrazú") are one region shown twice; dim_coffee picks one
-- spelling per key. One row per such key, with its spellings and how many coffees carry them.
{{ config(severity='error') }}
select origin_country, {{ origin_region_key('origin_region') }} as region_key,
       list(distinct origin_region order by origin_region) as spellings, count(*) as coffees
from {{ ref('public_coffee') }}
where origin_region is not null
group by all
having count(distinct origin_region) > 1
