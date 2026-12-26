-- Market summary by origin x process for coffees listed now (public coffees only). Origin is the ISO 3166-1 short name
-- and code (dim_coffee): a blend's or a multi-origin offer's list, or a continent, has none and stays out.
select
    (select max(last_seen) from {{ ref('public_coffee') }}) as as_of_run,
    c.origin_country, c.origin_country_code, {{ market_process('c.process') }} as process,
    {{ market_measures('c') }},
    {{ release_columns() }}
from {{ ref('public_coffee') }} as c
inner join {{ ref('dim_coffee') }} as d on d.coffee_id = c.coffee_id
where d.is_single_origin
group by c.origin_country, c.origin_country_code, {{ market_process('c.process') }}
