-- Report only: `coffeedata build` runs it after the gate (tag report_only), so it can never hold back a release.
{{ config(tags=['report_only']) }}
-- What this build's public tables change against the release customers get now (var previous_release: local copies
-- of the served release's files; empty when nothing was served): one row per added, removed or changed row, with
-- the reason the build can show for it. release_changes_explained warns on every 'unexplained' row and on every
-- comparison that couldn't be made in full; `coffeedata build` prints the counts per reason and records them in the
-- build's record (kind release_change) as the release's notes.
--   public_coffee (coffee_id): removed because its roaster left the public tables (roaster_left), or because its
--     product's latest record is no longer classified as coffee (reclassified); added because it was first seen
--     after the previous release's run (new), its roaster joined (roaster_joined), or it was seen by then and is
--     now classified as coffee (reclassified). Changed in place (comparing the business columns only: weeks_listed
--     and last_seen move every week by design): delisted, relisted, history_changed or attributes_changed.
--   history_changed: first_seen moved, or weeks_listed moved by other than the runs since the previous release in
--     which the coffee was seen (its weekly advance). That is an earlier version's classification flipping.
--   public_price_event (every column): removed with its coffee (coffee_left), added with it (coffee_joined), from a
--     run after the previous release's (new_run), or on a coffee whose history changed (history_changed: its events
--     are re-derived from the versions now counted as coffee). Any other added or removed event (a past price
--     rewritten on a coffee whose history didn't change) is unexplained.
--   public_roaster (roaster_id): removed when no coffee of it is left in dim_coffee (no_coffee_left), when it opted
--     out (opted_out), when it's no longer known from a public source (source), or when it's outside the US
--     (outside_us: public_roaster keeps US stores only), when another roaster_id serves the same store (alias:
--     public_roaster keeps the canonical id only), or when it is a chain (chain: more than chain_store_threshold
--     stores, or an override); added with its first public coffee (first_coffee: also a roaster that stops being a
--     chain, whose coffees all join with it). Changed in place: values_changed (last_ok_run, which moves every week, isn't compared).
--   public_market_weekly (origin_country, process): a cell lost (no_coffees_left) or new (new_cell) follows from
--     its qualifying coffees; a changed cell must have its qualifying coffees changed (coffees_changed).
--   schema: a compared column the served file lacks (missing_column:<col>, read as null), or a served table missing
--     (missing_table).
{%- set served = (var('previous_release_columns', {}) or {}).keys() | list %}
{%- set parts = [
    ('public_coffee', 'coffee_id', ref('rpt_coffee_changes')),
    ('public_price_event', "concat_ws('|', coffee_id, variant_id, run_date, event)", ref('rpt_event_changes')),
    ('public_roaster', 'roaster_id', ref('rpt_roaster_changes')),
    ('public_market_weekly', "origin_country || '|' || process", ref('rpt_cell_changes')),
] %}
{%- for table, item, changes in parts %}
select '{{ table }}' as table_name, {{ item }} as item, change, reason
from {{ changes }}
{%- if table not in served %}
where false  -- the served release has no such table: nothing to compare with
{%- endif %}
union all by name
{%- endfor %}
select table_name, item, 'schema' as change, reason
from {{ ref('rpt_schema_gaps') }}
