-- One row per product and description Claude extracted the attributes of: stg_enrichments' rows with method llm. The
-- rules' own rows there are from before the build ran the rules itself (int_products), so nothing reads them.
select
    roaster_id, product_id, body_hash, origin_country, origin_region, producer, process, varietals,
    elevation_masl_min, elevation_masl_max, roast_level, tasting_notes, is_blend, is_decaf
from {{ ref('stg_enrichments') }}
where method = 'llm'
