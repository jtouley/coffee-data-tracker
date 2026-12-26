-- One row per release (side: previous, current) and market cell: a hash of its qualifying coffees
-- (public_market_weekly's filter) and what each contributes, so two releases' cells compare in one value.
{% for side, table in [('previous', ref('rpt_previous_coffees')), ('current', ref('public_coffee'))] -%}
select
    '{{ side }}' as side, origin_country, {{ market_process('process') }} as market_process,
    md5(string_agg(concat_ws('|', coffee_id, roaster_id, in_stock, price_per_100g), ',' order by coffee_id))
        as contents
from {{ table }}
where {{ is_single_origin() }}
group by origin_country, market_process
{{ 'union all by name' if not loop.last }}
{% endfor %}
