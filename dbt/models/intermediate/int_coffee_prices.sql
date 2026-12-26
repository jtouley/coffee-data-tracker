-- One row per product with a bag in its latest record: its lowest prices, its sizes and whether any bag is in stock.
select
    coffee_id,
    bool_or(available) as any_available,
    min(price_usd) filter (where price_usd > 0) as min_price_usd,
    min({{ price_per_100g('price_usd', 'grams') }})
        filter (where available and not is_wholesale and {{ is_retail_bag('price_usd', 'grams') }}) as price_per_100g,
    list(distinct grams order by grams) filter (where grams is not null) as bag_sizes_g
from {{ ref('int_coffee_variants') }}
group by coffee_id
