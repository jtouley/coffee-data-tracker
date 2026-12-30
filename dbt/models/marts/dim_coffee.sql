-- Every coffee ever seen, with its most recent listing. Delisted coffees stay (is_listed = false), so price
-- history and shots that reference them keep resolving. Whether a product is coffee, and its attributes, come
-- from stg_products (the current rules over the raw snapshots), so rebuilding from the same lake gives the same
-- table. The owner's include or exclude (stg_snapshots.decision) overrides the classifier (macro decided).
with s as (
    select s.*, {{ decided('s.decision', 'p.is_coffee') }} as is_coffee, p.classified_by, p.verdict_model
    from {{ ref('stg_snapshots') }} s join {{ ref('stg_products') }} p using (input_hash)
),
seen as (
    select coffee_id, min(run_date) as first_seen, max(run_date) as last_seen, count(*) as weeks_listed
    from s where is_coffee group by coffee_id
),
-- The latest record decides: a product the classifier no longer considers coffee drops out entirely.
-- Each variant's grams are the bag-weight rules' (stg_variant_grams, by position): the crawler's reading of the
-- option's title, corrected where it misread it, and filled from the product title or description where the
-- options state no weight (coffeedata.bag_weight; eval/bag_grams).
-- A coffee whose version has no row there keeps its stored grams (variant_grams_are_valid fails the build first).
latest as (
    select l.* replace (
        if(g.grams is null, l.variants,
           list_transform(l.variants, lambda v, i: struct_update(v, grams := g.grams[i]))) as variants)
    from (
        select * from s qualify row_number() over (partition by coffee_id order by run_date desc) = 1
    ) l
    left join {{ ref('stg_variant_grams') }} g using (grams_key)
    where l.is_coffee
),
-- Claude's extraction of a description, where there is one, replaces the rules' attributes for it (but process,
-- below).
llm as (select * from {{ ref('stg_enrichments') }} where method = 'llm'),
attrs as (
    select
        l.coffee_id, p.clean_title, p.is_wholesale,
        if(e.roaster_id is null, p.origin_country, e.origin_country) as origin_country,
        if(e.roaster_id is null, p.origin_region, e.origin_region) as origin_region,
        if(e.roaster_id is null, p.producer, e.producer) as producer,
        -- Process: the current rules' answer where they give one (eval/process measures them), Claude's only where
        -- the rules abstain; an older Claude row never overrides what today's rules read.
        coalesce(p.process, e.process) as process,
        if(e.roaster_id is null, p.varietals, e.varietals) as varietals,
        if(e.roaster_id is null, p.elevation_masl_min, e.elevation_masl_min) as elevation_masl_min,
        if(e.roaster_id is null, p.elevation_masl_max, e.elevation_masl_max) as elevation_masl_max,
        if(e.roaster_id is null, p.roast_level, e.roast_level) as roast_level,
        if(e.roaster_id is null, p.tasting_notes, e.tasting_notes) as tasting_notes,
        if(e.roaster_id is null, p.is_blend, e.is_blend) as is_blend,
        if(e.roaster_id is null, p.is_decaf, e.is_decaf) as is_decaf,
        if(e.roaster_id is null, 'rules', 'llm') as enrichment_method,
        -- false, not null, for one the owner included that the rules call not coffee: they extracted nothing
        coalesce(not p.needs_llm, false) as rules_complete
    from latest l
    join {{ ref('stg_products') }} p using (input_hash)
    left join llm e using (roaster_id, product_id, body_hash)
),
variants as (
    select coffee_id, a.is_wholesale, v.* from latest join attrs a using (coffee_id), unnest(variants) as t(v)
),
prices as (
    select
        coffee_id,
        bool_or(coalesce(available, true)) as any_available,
        min(price_usd) filter (where price_usd > 0) as min_price_usd,
        -- A price outside $0.50-$100 per 100 g is a misread weight or price, not a real bag. Wholesale bags and
        -- cases get no per-weight price, so they stay out of medians and price sorting.
        min(round(price_usd / grams * 100, 2)) filter (where not is_wholesale and grams between 150 and 2500
                                                         and price_usd > 0
                                                         and coalesce(available, true)
                                                         and price_usd / grams * 100 between 0.5 and 100)
            as price_per_100g,
        list(distinct grams order by grams) filter (where grams is not null) as bag_sizes_g
    from variants group by coffee_id
),
notes as (
    select a.coffee_id,
           list(distinct f.category order by f.category) filter (where f.category is not null) as flavor_categories
    from attrs a
    left join lateral (select unnest(a.tasting_notes) as note) n on true
    left join {{ ref('flavor_lexicon') }} f on f.note = n.note
    group by a.coffee_id
),
coffee as (
select
    l.coffee_id, l.roaster_id, r.roaster_name, r.state as roaster_state, r.country as roaster_country, rs.is_chain,
    l.product_id, l.handle,
    -- Links come from roasters' feeds; keep only plain http(s) ones (no javascript:, data:, ...).
    a.clean_title as title, case when regexp_full_match(l.url, 'https?://[^\s"<>]+') then l.url end as url,
    l.image, l.platform, s.first_seen, s.last_seen, s.weeks_listed,
    run.is_current as is_listed,
    -- Origin as ISO 3166-1 (int_origin_country): the short name and alpha-2 code, null when the captured value
    -- isn't one country (a blend's list, a continent, an unmapped spelling); the captured value stays beside them. A
    -- sub-national place the spelling names (Hawaii) fills origin_region when the extraction gave none.
    -- origin_country_display is the name the site shows (var origin_names: the ISO name or a common one). A blank
    -- captured origin counts as none.
    iso.iso_short_name as origin_country, iso.alpha2 as origin_country_code,
    iso.display_name as origin_country_display, if(trim(a.origin_country) = '', null, a.origin_country) as origin_country_raw,
    coalesce(a.origin_region, iso.region) as origin_region, a.producer, a.process, a.varietals, a.elevation_masl_min,
    a.elevation_masl_max, a.roast_level, a.tasting_notes, coalesce(n.flavor_categories, []) as flavor_categories,
    coalesce(a.is_blend, false) as is_blend, coalesce(a.is_decaf, false) as is_decaf,
    a.enrichment_method, a.rules_complete, a.is_wholesale,
    -- What decided that the latest version is coffee: Claude's verdict (and its model) or the rules
    -- (verdicts_cover_catalog checks the share).
    l.classified_by, l.verdict_model,
    run.is_current and coalesce(p.any_available, false) as in_stock,
    -- What a shopper can get now versus the roaster's back catalog. Every coffee is kept either way; a sold-out
    -- coffee the roaster tags as archived or a past offering is history, not "out of stock for now".
    case
        when not run.is_current then 'delisted'
        -- A preorder tag whose ship date (e.g. preorder-ship-date:2026-11-05) has passed is left over: available.
        when coalesce(p.any_available, false) and list_bool_or(list_transform(l.tags, lambda t:
            regexp_matches(lower(t), '\bpre[-_ ]?(order|sale)|\bupcoming\b|coming[-_ ]soon')))
            and not coalesce(list_bool_or(list_transform(l.tags, lambda t: try_cast(nullif(regexp_extract(
                lower(t), 'ship[-_ ]?date\W*(\d{4}-\d{2}-\d{2})', 1), '') as date) < l.run_date)), false)
            then 'preorder'
        when coalesce(p.any_available, false) then 'available'
        when list_bool_or(list_transform(l.tags, lambda t:
            regexp_matches(lower(t), 'archive|discontinued|past[-_ ]offering'))) then 'archived'
        else 'sold_out'
    end as catalog_status,
    l.published_at,
    p.min_price_usd, p.price_per_100g, p.bag_sizes_g,
    {{ release_columns() }}
from latest l
join seen s using (coffee_id)
join attrs a using (coffee_id)
join {{ ref('stg_runs') }} run using (roaster_id, run_date)
left join {{ ref('stg_registry') }} r using (roaster_id)
left join {{ ref('int_roaster_state') }} rs using (roaster_id)  -- is_chain (the store-count rule and its overrides)
left join notes n using (coffee_id)
left join prices p using (coffee_id)
left join {{ ref('int_origin_country') }} iso on iso.raw_value = a.origin_country
-- One store's coffees once: an alias's (int_roaster_state: another roaster_id serves the same store) are the
-- canonical id's own products, so every consumer of this table (the public tables, the marts, the quality tests,
-- dim_roaster's counts) counts the canonical id's alone.
where l.roaster_id not in (
    select roaster_id from {{ ref('int_roaster_state') }} where roaster_id <> canonical_roaster_id
)
),
-- One spelling per origin region within an origin country (macro origin_region_key: case, spacing, hyphens and
-- accents): "Sul De Minas" and "Sul-de-Minas" show as "Sul de Minas". The spelling shown has the most accented
-- (non-ASCII) letters, since an accent is information an unaccented form lost (Tarrazú, not Tarrazu), so a form
-- once seen keeps winning; then the one most of the group's coffees carry; then the one whose words are capitalised
-- as a place name is (macro origin_region_miscapitalised: particles such as de and la in lower case after the first
-- word); then fewer capitals; then the first in byte order. Never across countries: a coffee with no country groups
-- only with others that have none. The captured value stays in stg_products and stg_enrichments.
region_spelling as (
    select origin_country, origin_region, {{ origin_region_key('origin_region') }} as region_key, count(*) as n
    from coffee where origin_region is not null group by all
),
region_shown as (
    select origin_country, origin_region,
           first_value(origin_region) over (
               partition by origin_country, region_key
               order by length(regexp_replace(origin_region, '[\x00-\x7F]', '', 'g')) desc, n desc,
                        {{ origin_region_miscapitalised('origin_region') }},
                        length(regexp_replace(origin_region, '[^\p{Lu}]', '', 'g')), origin_region
           ) as shown
    from region_spelling
)
select c.* replace (coalesce(r.shown, c.origin_region) as origin_region)
from coffee c
left join region_shown r on r.origin_country is not distinct from c.origin_country and r.origin_region = c.origin_region
