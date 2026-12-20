{#- One store, one roaster_id, and which host it is crawled at: the rules, written once. dbt calls these macros
    (int_roaster_state, the host tests) and the crawl's registry.STATE_SQL renders this same file with jinja2
    (registry.alias_macros), so the crawl skips exactly what dbt calls an alias or a held move. Plain SQL only:
    no ref(), var() or other dbt context in here.
    tests/test_registry.py checks that the SQL host key equals registry.host_key; tests/test_dbt.py checks that
    Python and dbt give every roaster the same status and canonical id. -#}

{#- A resolved host as one store's key: registry.normalize_domain's rule (lower case; no scheme, path, query, port or
    surrounding dots; no leading www/www2/locations/shop/store label), so www.Jonescoffeeroasters.com:443 and
    jonescoffeeroasters.com are one key. -#}
{% macro host_key(host) -%}
regexp_replace(trim(split_part(split_part(split_part(regexp_replace(lower(trim({{ host }})), '^[a-z]+://', ''), '/', 1), '?', 1), ':', 1), '.'), '^(www\d?|locations|shop|store)\.', '')
{%- endmacro %}

{#- A host on the roaster's own site: its key is the roaster's key, or under it (www.r.com, shop.r.com and
    r.com are on r.com's site; r.co, r.com.evil.net and other.com are not). netguard.on_site's rule, over host keys.
    tests/test_registry.py checks the two agree. -#}
{% macro on_own_site(host, roaster_id) -%}
({{ host_key(host) }} = {{ host_key(roaster_id) }} or ends_with({{ host_key(host) }}, '.' || {{ host_key(roaster_id) }}))
{%- endmacro %}

{#- Each host a roaster's products were read under (roaster_id, host key), from every stored product's url: the
    crawl writes a product's url on the host it read (the Shopify and Squarespace adapters build it from the host;
    WooCommerce's permalink and a generic page are the store's own). `snapshots` is the raw table (dbt's
    base_snapshots, the crawl's lake.scan('snapshots')), so both sides read the same rows. -#}
{% macro read_hosts(snapshots) -%}
select distinct roaster_id, {{ host_key('url') }} as host
from {{ snapshots }}
where roaster_id is not null and nullif(url, '') is not null
{%- endmacro %}

{#- The owner's confirmed moves (the admin's POST /api/roasters/{roaster_id}/move, carried by the decisions snapshot
    as `moves`: [{roaster_id, host}]) as a relation. dbt passes var confirmed_moves, the crawl the served snapshot's
    list (decisions.confirmed_moves); none: no row. -#}
{% macro confirmed_moves(moves) -%}
select null::varchar as roaster_id, null::varchar as host where false
{%- for m in moves %}
union all select '{{ m.roaster_id | replace("'", "''") }}', '{{ m.host | replace("'", "''") }}'
{%- endfor %}
{%- endmacro %}

{#- A cross-domain move held until it is confirmed: the roaster's host is off its own site (on_own_site), and neither
    the owner confirmed that host for it (`confirmed`, macro confirmed_moves) nor were its products ever read under
    that host (`read`, macro read_hosts: grandfathered, the store the crawl already published from). A redirect to
    another domain is never adopted on the redirect's word alone: a lapsed domain bought by a stranger redirects too
    (2026-12-14: kairoscoffeeroaster.com to a gambling site). A held roaster is never crawled (status
    moved_unconfirmed); it is still probed, so a probe back on its own site frees it. -#}
{% macro move_held(roaster_id, host, read, confirmed) -%}
(not {{ on_own_site(host, roaster_id) }}
     and not exists (select 1 from {{ confirmed }} cm
                     where cm.roaster_id = {{ roaster_id }} and {{ host_key('cm.host') }} = {{ host_key(host) }})
     and not exists (select 1 from {{ read }} rh
                     where rh.roaster_id = {{ roaster_id }}
                       and (rh.host = {{ host_key(host) }} or ends_with(rh.host, '.' || {{ host_key(host) }}))))
{%- endmacro %}

{#- The key is, or is under, a host many unrelated domains resolve to (config/shared_hosts.csv: social and ordering
    platforms, domain parking and for-sale pages, link shorteners, directories). Sharing one is no evidence of one
    store, so such a key never groups. -#}
{% macro is_shared_host(key, shared_hosts) -%}
exists (select 1 from {{ shared_hosts }} sh where {{ key }} = sh.host or ends_with({{ key }}, '.' || sh.host))
{%- endmacro %}

{#- Known from a source whose data the public tables may carry: Overture (overture, or overture-<release>), the
    curated seed or a manual add, never OpenStreetMap (ODbL) alone. `sources` is one source or several joined with +;
    a whole source name must match, so a name that only starts like one (manual-osm-import, curated-from-osm) is not
    open. stg_registry takes every published registry value (name, city, state) from such a source when the roaster
    has one (#90). -#}
{% macro is_open_source(sources) -%}
regexp_matches(coalesce({{ sources }}, ''), '(^|\+)(overture(-[^+]+)?|curated|manual)(\+|$)')
{%- endmacro %}

{#- One registry record's source is open: the whole value is one open source. A record tagged with several sources
    (overture+osm) is not an open record, since its values may be the other source's. -#}
{% macro is_open_record_source(source) -%}
regexp_full_match(coalesce({{ source }}, ''), 'overture(-[^+]+)?|curated|manual')
{%- endmacro %}

{#- Known from a source the public tables may list (public_roaster's rule), and in the US. -#}
{% macro is_publishable(sources, country) -%}
({{ is_open_source(sources) }} and coalesce({{ country }}, 'US') = 'US')
{%- endmacro %}

{#- Each roaster's canonical id, over `base` (one row per roaster: roaster_id, host, opted_out, alias_of, sources,
    country, first_added, first_catalog_run) and `shared_hosts` (a relation with a `host` column).

    Grouping never reads the crawl status, so a store that is down, reads no coffee for a week, or is parked for a
    run keeps its aliases: the group changes only when a later successful probe resolves a member to another host
    (host is the last ok probe's), or by hand (alias_of, opted_out, sources). Every roaster groups whatever its
    status, except one whose id or host key is a shared host. A dropped roaster (not a roaster: NOT_A_ROASTER_SITE,
    the admin's flags) is removed from `base` before this runs, so it never groups, as alias or canonical.

    The canonical id of a group, in order:
      1. an opted-out one: an opt-out covers the whole store, so its other domains become aliases, never crawled or
         published;
      2. a publishable one (is_publishable), so an OSM-only id never hides a publishable store;
      3. the one whose catalog was read first (first_catalog_run, which only ever moves earlier: history): the id
         already published keeps the store, so a domain found later, read once or not at all, never takes it over;
      4. the id equal to the key; 5. one whose first label is the key's (unionroasters.co for unionroasters.com);
      6. a curated one; 7. the earliest added (null: from the seed alone, so the oldest); 8. the first by name.
    A hand-checked alias_of (a rebrand whose old domain doesn't redirect) overrides the host: the roaster joins the
    store of the roaster it names. -#}
{% macro roaster_canonical(base, shared_hosts) -%}
with host_groups as (
    select roaster_id,
           first_value(roaster_id) over (
               partition by k
               order by opted_out desc, {{ is_publishable('sources', 'country') }} desc,
                        first_catalog_run asc nulls last, roaster_id = k desc,
                        split_part(roaster_id, '.', 1) = split_part(k, '.', 1) desc,
                        regexp_matches(coalesce(sources, ''), '(^|\+)curated') desc, first_added asc nulls first,
                        roaster_id
           ) as host_canonical
    from (select *, {{ host_key('host') }} as k from {{ base }}) h
    where alias_of is null
      and not {{ is_shared_host('k', shared_hosts) }}
      and not {{ is_shared_host(host_key('roaster_id'), shared_hosts) }}
)
-- alias_of names a roaster; its store's canonical id is that roaster's (an alias_of target that is itself an alias of
-- its host group never makes a chain)
select b.roaster_id, coalesce(t.host_canonical, b.alias_of, g.host_canonical, b.roaster_id) as canonical_roaster_id
from {{ base }} b
left join host_groups g on g.roaster_id = b.roaster_id
left join host_groups t on t.roaster_id = b.alias_of
{%- endmacro %}
