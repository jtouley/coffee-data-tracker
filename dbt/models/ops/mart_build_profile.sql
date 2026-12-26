-- This build's catalog and run in a few numbers. Each build appends them to the lake's builds table: the next
-- build's catalog_volume_vs_last_build test compares the volume metrics with the served build's, and
-- build_metrics_in_band compares the volume metrics and the ok shares, and fill_and_freshness_in_band the filled
-- shares and the share seen this run, with the recent passing builds' (that is how their history accumulates).
-- Listed means the current catalog, as on the site: a roaster's archived back catalog appearing or growing is not a
-- swing in the market, and wholesale listings (a roaster's wholesale twin of a retail coffee) aren't counted as more
-- coffees.
--   run_catalog_ok_share: the share of the run's expected roasters that have a catalog (run_completeness
--     has_catalog) that it fetched with products; adapter_ok_share:<adapter> is the same per adapter, and
--     adapter_roasters:<adapter> how many such roasters each adapter has.
--   filled_share:<column> (origin_country, process, roast_level, price_per_100g): the share of listed coffees with
--     that column filled in. A break in extraction or enrichment (Claude down, a prompt or rules regression) leaves
--     nulls, which accepted_values lets through.
--   listed_seen_this_run_share: the share of listed coffees last seen in this run (as_of_run, else the latest
--     counted run). A partial fetch keeps its unread products listed, so this is below 1 in a normal week.
--   run_quarantined: the run's roasters quarantined after crashing their crawl twice (fetch status crashed), which
--     the ok shares leave out; not banded.
--   Per adapter, over its roasters with a catalog (adapter_volume_in_band bands them, low side only):
--     adapter_attempted_ok_share:<adapter>: catalog_ok among the roasters the run tried. Unlike adapter_ok_share
--       it doesn't fall when a run simply tries fewer roasters (run_is_complete judges that), only when the
--       platform's fetches fail.
--     adapter_same_store_products:<adapter>: products this run over products in each roaster's previous fetch that
--       brought products, over the roasters fetched with products both times: a platform whose fetches "succeed"
--       with fewer products (a challenge page, a truncated listing) shows as a drop below 1.
--     adapter_same_store_priced:<adapter>: the same ratio for products with a priced variant: a price wipe on one
--       platform. Both ratios leave out roasters whose fetch failed (the ok shares count those).
--   accepted_volume_change (1: this build was let through with --accept-volume-change) and accepted_overrides
--     (accept overrides in the lake when it was built): where the bands' history starts again.
with catalog as (
    select roaster_id, run_date, adapter, attempted, catalog_ok from {{ ref('run_completeness') }} where has_catalog
),
listed as (
    select roaster_id, in_stock, last_seen, origin_country, process, roast_level, price_per_100g
    from {{ ref('dim_coffee') }}
    where is_retail_current
),
same_store as (
    -- the roasters this run read a catalog of that an earlier run had read one of too
    select c.adapter, f.products, f.priced, f.previous_products, f.previous_priced
    from {{ ref('run_completeness') }} as c
    inner join {{ ref('int_catalog_reads') }} as f on f.roaster_id = c.roaster_id and f.run_date = c.run_date
    where c.has_catalog and c.catalog_ok and f.previous_products is not null
)
select 'listed_coffees' as metric, cast(count(*) as double) as value
from listed
union all by name
select 'in_stock_coffees' as metric, cast(count(*) as double) as value
from listed
where in_stock
union all by name
select 'roasters_with_coffee' as metric, cast(count(distinct roaster_id) as double) as value
from listed
union all by name
select 'suspect_runs_latest_week' as metric, cast(count(*) as double) as value
from {{ ref('int_run_quality') }}
where suspect and override_action is null
    and run_date = (select max(run_date) from {{ ref('int_run_quality') }})
union all by name
select 'run_roasters_expected' as metric, cast(count(*) as double) as value
from {{ ref('run_completeness') }}
union all by name
select 'run_attempted_share' as metric, cast(coalesce(avg(cast(attempted as int)), 0) as double) as value
from {{ ref('run_completeness') }}
union all by name
select 'run_ok_share' as metric, cast(coalesce(avg(cast(ok as int)), 0) as double) as value
from {{ ref('run_completeness') }}
union all by name
select 'run_quarantined' as metric, cast(count(*) filter (where quarantined) as double) as value
from {{ ref('run_completeness') }}
union all by name
select 'run_catalog_roasters' as metric, cast(count(*) as double) as value
from catalog
union all by name
select 'run_catalog_ok_share' as metric, cast(coalesce(avg(cast(catalog_ok as int)), 0) as double) as value
from catalog
union all by name
select 'adapter_roasters:' || adapter as metric, cast(count(*) as double) as value
from catalog
group by adapter
union all by name
select 'adapter_ok_share:' || adapter as metric, cast(avg(cast(catalog_ok as int)) as double) as value
from catalog
group by adapter
union all by name
select 'adapter_attempted_ok_share:' || adapter as metric, cast(avg(cast(catalog_ok as int)) as double) as value
from catalog
where attempted
group by adapter
union all by name
select
    'adapter_same_store_products:' || adapter as metric,
    cast(sum(products) / sum(previous_products) as double) as value
from same_store
group by adapter
union all by name
select 'adapter_same_store_priced:' || adapter as metric, cast(sum(priced) / sum(previous_priced) as double) as value
from same_store
where previous_priced > 0 and priced is not null
group by adapter
union all by name
{%- for column in ['origin_country', 'process', 'roast_level', 'price_per_100g'] %}
select
    'filled_share:{{ column }}' as metric,
    cast(coalesce(avg(cast({{ column }} is not null as int)), 0) as double) as value
from listed
union all by name
{%- endfor %}
select
    'listed_seen_this_run_share' as metric,
    cast(coalesce(avg(cast(l.last_seen = b.counted_run_date as int)), 0) as double) as value
from listed as l
cross join {{ ref('int_build_run') }} as b
union all by name
select 'accepted_volume_change' as metric, cast({{ 1 if var('accept_volume_change') else 0 }} as double) as value
union all by name
select 'accepted_overrides' as metric, cast(count(*) as double) as value
from {{ ref('base_run_overrides') }}
where roaster_id is not null and action = 'accept'
