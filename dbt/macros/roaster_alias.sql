{#- What the models that decide a roaster's store and sources share. The crawl runs those models' files itself
    (coffeedata.dbt_sql, registry.state_models), so it skips exactly what dbt calls an alias. Plain SQL only: no ref(),
    var() or other dbt context in here. tests/test_registry.py checks that host_key equals registry.host_key. -#}

{#- A resolved host as one store's key: registry.normalize_domain's rule (lower case; no scheme, path, query, port or
    surrounding dots; no leading www/www2/locations/shop/store label), so www.Jonescoffeeroasters.com:443 and
    jonescoffeeroasters.com are one key. -#}
{% macro host_key(host) -%}
regexp_replace(trim(split_part(split_part(split_part(regexp_replace(lower(trim({{ host }})), '^[a-z]+://', ''), '/', 1), '?', 1), ':', 1), '.'), '^(www\d?|locations|shop|store)\.', '')
{%- endmacro %}

{#- The key is, or is under, a host many unrelated domains resolve to (config/shared_hosts.csv: social and ordering
    platforms, domain parking and for-sale pages, link shorteners, directories). Sharing one is no evidence of one
    store, so such a key never groups. -#}
{% macro is_shared_host(key, shared_hosts) -%}
exists (select 1 from {{ shared_hosts }} sh where {{ key }} = sh.host or ends_with({{ key }}, '.' || sh.host))
{%- endmacro %}

{#- A roaster's state as its two-letter USPS code (MI, DC, PR): for a US roaster, a leading "US-" is stripped. That is
    the ISO 3166-2 form Overture's places give (US-MI), which discovery wrote into the lake until it wrote the code
    itself (discover.usps_state); the seed and the issue form give the code already. A roaster outside the US keeps
    its value as written (a hand-checked seed country over a US place's record), and the public tables leave it out
    anyway (is_publishable). A US value that is still no USPS code is the gate's to catch
    (the public catalog's foreign keys to usps_states). int_registry_picked calls it once, so dim_roaster, both public tables and the
    crawl read the code; tests/test_registry.py checks it against discover.usps_state. -#}
{% macro usps_state(state, country) -%}
case when {{ country }} = 'US' then regexp_replace({{ state }}, '^US-', '') else {{ state }} end
{%- endmacro %}

{#- Known from a source whose data the public tables may carry: Overture (overture, or overture-<release>), the
    curated seed or a manual add, never OpenStreetMap (ODbL) alone. `sources` is one source or several joined with +;
    a whole source name must match, so a name that only starts like one (manual-osm-import, curated-from-osm) is not
    open. int_registry takes every published registry value (name, city, state) from such a source when the roaster
    has one (#90). -#}
{% macro is_open_source(sources) -%}
regexp_matches(coalesce({{ sources }}, ''), '(^|\+)(overture(-[^+]+)?|curated|manual)(\+|$)')
{%- endmacro %}

{#- One registry record's source is open: the whole value is one open source. A record tagged with several sources
    (overture+osm) is not an open record, since its values may be the other source's. -#}
{% macro is_open_record_source(source) -%}
regexp_full_match(coalesce({{ source }}, ''), 'overture(-[^+]+)?|curated|manual')
{%- endmacro %}
