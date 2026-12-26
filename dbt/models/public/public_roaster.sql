-- Roasters eligible for public release:
--   * not opted out
--   * has contributed at least one coffee (the registry also holds roasters never fetched)
--   * known from a source other than OpenStreetMap (Overture, the curated seed, or a manual add). Roasters known
--     *only* from OpenStreetMap (ODbL) are excluded. The filter is per roaster; per field, int_registry takes a
--     roaster's name, city and state from those open sources only, never from OpenStreetMap (#90), and
--     tests/public_values_have_open_provenance.sql holds the line.
--   * in the US: the dataset covers US roasters (contracts/public-catalog.odcs.yaml, coffee-data.odps.yaml). A
--     store outside it (int_registry.country, a hand-checked seed correction) stays in the lake and the internal
--     marts, never in the public tables, which all follow this one (public_coffee joins it).
--   * its store's canonical id: an alias (dim_roaster.status 'alias', another roaster_id serving the same store)
--     has no coffee in dim_coffee, so it is left out with its coffees and price events. Its products are the
--     canonical id's own (the same store's product ids), so no history moves across;
--     tests/public_roasters_unique_by_host.sql holds the line.
--   * not a chain (dec_roaster_crawl.is_chain: more than chain_store_threshold stores, or a hand-checked override in
--     seeds/chain_overrides.csv). A chain is still crawled and stays in the lake and the internal marts. This is the
--     one place that decides it: public_coffee joins this table, public_price_event and public_market_weekly read
--     public_coffee, and the site, the public dataset and the Snowflake and Databricks shares read these tables.
--     tests/public_tables_have_no_chain.sql holds the line.
select
    r.roaster_id, r.roaster_name, r.city, r.state, r.platform, r.status, r.coffees_listed, r.coffees_in_stock,
    r.last_ok_run, {{ release_columns() }}
from {{ ref('dim_roaster') }} as r
where not r.opted_out
    and exists (select 1 from {{ ref('dim_coffee') }} as c where c.roaster_id = r.roaster_id)
    and r.is_publishable
    and not r.is_chain
