{%- set fields = ['name', 'city', 'state'] -%}
{#- ISO 3166-1 alpha-2. The seed states it per roaster (a hand-checked correction for a store outside the US); a
    roaster the lake alone lists came from discovery, which keeps US places only. -#}
{%- set country = "coalesce(s.country, 'US')" -%}
{%- set is_open = '(coalesce(s.is_open_source, false) or coalesce(a.has_open_source, false))' -%}
{%- set dropped = var('not_roasters', []) -%}
-- One row per roaster the registry knows, with its values picked: the seed list (stg_roaster_seed) and the roasters
-- the lake adds (int_registry_added), less the ones the build's snapshot flags not a roaster (var not_roasters; the
-- admin's Sources page).
-- Field-level provenance (#90). A roaster known from an open source, in the seed or the lake, gets open values only:
-- per field, the lake's newest non-null open value, else the seed's when its sources are open. A later OpenStreetMap
-- record (ODbL) never replaces them, and a value only OpenStreetMap gave stays null. A roaster known only from
-- OpenStreetMap never reaches the public tables; it keeps the lake's newest values, else the seed's.
select
    coalesce(s.roaster_id, a.roaster_id) as roaster_id,
    {%- for f in fields %}
    case
        when not {{ is_open }} then coalesce(a.{{ f }}, s.{{ f }})
        when s.is_open_source then coalesce(a.open_{{ f }}, s.{{ f }})
        else a.open_{{ f }}
    end as {{ f }}_raw,
    {%- endfor %}
    {{ usps_state('state_raw', country) }} as state,
    -- The store count: the US Overture places that list this website and are roasteries (tagged coffee_roastery, or
    -- a coffee place with "roast" in its name: discover.overture), as the seed recorded it; for a roaster the lake
    -- alone lists, the most any discovery row counted (an OSM row counts 1). A cafe not tagged as a roastery isn't
    -- counted, so a chain of cafes can read low (config/seeds/chain_overrides.csv). dec_roaster_crawl decides is_chain.
    coalesce(s.locations, a.locations, 1) as locations,
    coalesce(a.opted_out, false) or coalesce(s.opted_out, false) as opted_out,
    concat_ws('+', s.sources, a.sources) as sources,
    -- known from a source the public tables may list, and in the US (public_roaster's rule)
    {{ is_open }} and {{ country }} = 'US' as is_publishable,
    s.seed_host, s.seed_platform, s.seed_probed, {{ country }} as country,
    -- Hand-checked: another roaster_id that serves the same store (a rebrand whose old domain doesn't redirect, so
    -- the resolved host can't show it). dec_roaster_state makes this roaster an alias of it; null: decided by host.
    s.alias_of,
    a.first_added,  -- when the lake first listed it (null: from the seed list alone)
    -- when the lake first recorded its opt-out; null: not opted out, or opted out in the seed list, which has no date
    case when s.opted_out is not true then a.opted_out_at end as opted_out_at
from {{ ref('stg_roaster_seed') }} as s
full outer join {{ ref('int_registry_added') }} as a on a.roaster_id = s.roaster_id
{%- if dropped %}
where coalesce(s.roaster_id, a.roaster_id) not in ({{ sql_strings(dropped) }})
{%- endif %}
