-- One row per coffee, bag size and counted run that listed it, beside the bag's observation before and after, with the
-- change it shows (event), null for none. Derived entirely from the raw snapshots, so a failed fetch can never look
-- like a delisting and re-running a week changes nothing. fct_price_event reads the changes.
-- Only coffees in dec_catalog, and of those only the versions that are coffee: a product whose latest version isn't
-- coffee drops out entirely, with its history, so no event points at a coffee the catalog doesn't have. Without this,
-- a product the verdicts reclassified read as `removed` (2026-11-16: 1,313 events).
-- Prices are USD only (int_snapshots: price_usd is null for a price in another currency, is_usd false): a price event
-- needs both sides in USD, so a currency the store states for the first time never reads as a price change. A USD
-- price is compared with the bag's previous USD observation (window same_currency), so a run priced in another currency
-- in between doesn't hide a USD to USD change. previous_price_run is the run previous_price_usd comes from.
select
    v.coffee_id, v.variant_id, v.run_date, v.position, v.roaster_id, v.fetched_at, v.price_usd, v.available,
    lag(v.run_date) over bag as previous_run,
    lead(v.run_date) over bag as next_run,
    lag(v.available) over bag as previous_available,
    lag(v.run_date) over same_currency as previous_same_currency_run,
    case when v.is_usd then lag(v.price_usd) over same_currency else lag(v.price_usd) over bag end
        as previous_price_usd,
    case when v.is_usd then previous_same_currency_run else previous_run end as previous_price_run,
    r.next_complete_run,
    -- The bag's first observation is new; one after a complete run that didn't list it is relisted (the run
    -- fct_price_event marks it removed at). A partial run can't show a bag was gone: with only partial runs before it,
    -- nothing was removed, so nothing is relisted.
    case
        when previous_run is null then 'new'
        when previous_run < r.prev_complete_run then 'relisted'
        when v.is_usd and previous_same_currency_run is not null and v.price_usd is distinct from previous_price_usd
            then 'price'
        when v.available is distinct from previous_available then 'availability'
    end as event
from {{ ref('int_snapshot_variants') }} as v
inner join {{ ref('dec_catalog') }} as c on c.coffee_id = v.coffee_id
inner join {{ ref('dec_product_versions') }} as d on d.coffee_id = v.coffee_id and d.input_hash = v.input_hash
inner join {{ ref('int_runs') }} as r on r.roaster_id = v.roaster_id and r.run_date = v.run_date
where d.is_coffee
window
    bag as (partition by v.coffee_id, v.variant_id order by v.run_date, v.position),
    same_currency as (partition by v.coffee_id, v.variant_id, v.is_usd order by v.run_date, v.position)
