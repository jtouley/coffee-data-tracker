-- Every coffee ever seen, with its most recent listing. Delisted coffees stay (is_listed = false), so price
-- history and shots that reference them keep resolving. Which products are coffees is dec_catalog's to say, and every
-- column here comes from the model that works it out, so rebuilding from the same lake gives the same table.
select
    c.coffee_id, c.roaster_id, r.roaster_name, r.state as roaster_state, r.country as roaster_country, rs.is_chain,
    l.product_id, l.handle, a.title,
    -- Links come from roasters' feeds; keep only plain http(s) ones (no javascript:, data:, ...).
    case when regexp_full_match(l.url, 'https?://[^\s"<>]+') then l.url end as url,
    l.image, l.platform, h.first_seen, h.last_seen, h.weeks_listed, s.is_listed,
    o.origin_country, o.origin_country_code, o.origin_country_display, a.origin_country_raw,
    og.region_shown as origin_region, a.producer, a.process, a.varietals, a.elevation_masl_min,
    a.elevation_masl_max, a.roast_level, a.tasting_notes, coalesce(f.flavor_categories, []) as flavor_categories,
    a.is_blend, a.is_decaf,
    a.enrichment_method, a.rules_complete, a.is_wholesale,
    -- What decided that the latest version is coffee: Claude's verdict (and its model) or the rules
    -- (verdicts_cover_catalog checks the share).
    a.classified_by, a.verdict_model, s.in_stock, s.catalog_status, l.published_at, p.min_price_usd,
    p.price_per_100g, p.bag_sizes_g, {{ release_columns() }},
    -- What counts as on sale now, decided here for every reader (macros in macros/catalog_rules.sql).
    {{ is_current() }} as is_current,
    {{ is_retail_current() }} as is_retail_current,
    {{ is_single_origin() }} as is_single_origin,
    is_retail_current and s.in_stock as is_buyable,
    coalesce({{ is_single_origin() }} and not rs.is_chain and r.country = 'US', false) as is_us_market
from {{ ref('dec_catalog') }} as c
inner join {{ ref('int_latest_records') }} as l on l.coffee_id = c.coffee_id
inner join {{ ref('dec_coffee_history') }} as h on h.coffee_id = c.coffee_id
inner join {{ ref('int_coffee_attributes') }} as a on a.coffee_id = c.coffee_id
inner join {{ ref('int_coffee_stock') }} as s on s.coffee_id = c.coffee_id
left join {{ ref('int_coffee_prices') }} as p on p.coffee_id = c.coffee_id
left join {{ ref('int_coffee_flavors') }} as f on f.coffee_id = c.coffee_id
left join {{ ref('int_coffee_origins') }} as o on o.coffee_id = c.coffee_id
left join {{ ref('dec_origin_regions') }} as og
    on og.region_country is not distinct from o.origin_country
        and og.region_key = {{ origin_region_key('o.origin_region') }}
left join {{ ref('int_registry') }} as r on r.roaster_id = c.roaster_id
left join {{ ref('dec_roaster_state') }} as rs on rs.roaster_id = c.roaster_id
