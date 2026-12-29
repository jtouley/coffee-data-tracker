{#- The rules that the usage project's contracts call by name (covenant.yaml, rules:). -#}
{% macro words_of(text) -%}
regexp_split_to_array({{ text }}, '[^\p{L}\p{N}]+')
{%- endmacro %}

{%- macro searched_name(text) -%}
lower(trim({{ text }}))
{%- endmacro %}

{#- A thing that the days are counted of, and its parts, as one text: an empty part and an empty text stay apart. -#}
{% macro counted_key(parts) -%}
cast(to_json({{ parts }}) as varchar)
{%- endmacro %}

{#- Seen on enough days: a text with a word outside the release's vocabulary needs more (design section 3). -#}
{% macro passes_for(known, often, very_often) -%}
({{ known }} and {{ often }}) or (not {{ known }} and {{ very_often }})
{%- endmacro %}

{#- An event of one kind that isn't a bot's: what a report counts. -#}
{% macro a_persons(event, bot, kind) -%}
{{ event }} = {{ kind }} and not {{ bot }}
{%- endmacro %}

{#- The one place of a kind that is small is not held back alone (complementary suppression): the first in turn of the
    others goes with it. -#}
{% macro second_held_back(small_places, nth) -%}
{{ small_places }} = 1 and {{ nth }} = 1
{%- endmacro %}

{#- A city by its name, not one of the groups the others count under. -#}
{% macro is_named_city(city) -%}
{{ city }} not like 'other%' and {{ city }} <> 'unknown'
{%- endmacro %}

{#- DB-IP's filler rows name no network's place (geo.is_filler, which tests/test_usage_dbt.py holds this to): an IPv6
    row reaching across `slash32s` or more /32s, the size of a registry's own allocation, or one placed at
    "CH, Fribourg, Murten/Morat", which DB-IP gives unannounced IPv6 space of any size. -#}
{% macro is_filler_range(ip_start, ip_end, country, region, city, slash32s) -%}
(left({{ ip_start }}, 24) <> '00000000000000000000ffff'
 and (cast('0x' || left({{ ip_end }}, 8) as ubigint) - cast('0x' || left({{ ip_start }}, 8) as ubigint) >= {{ slash32s }} - 1
      or ({{ country }} = 'CH' and {{ region }} = 'Fribourg' and {{ city }} = 'Murten/Morat')))
{%- endmacro %}

{#- A city's name without DB-IP's "(Neighbourhood)", so a block split by neighbourhood keeps its city, matches
    GeoNames, and the neighbourhood is never shown. -#}
{% macro city_name(city) -%}
nullif(regexp_replace({{ city }}, '\s*\(.*\)\s*$', ''), '')
{%- endmacro %}

{#- An address's 128 bits as 32 lowercase hex digits, the order the geo range table sorts in; IPv4 is IPv4-mapped
    (::ffff:a.b.c.d), as src/coffeedata/geo.py writes the table. `addr` is an address without its /length. Null for
    text that isn't an address. -#}
{% macro ip_to_hex(addr) -%}
{%- set byte = '(0?[0-9]{1,2}|1[0-9]{2}|2[0-4][0-9]|25[0-5])' -%}
case
    when regexp_full_match({{ addr }}, '({{ byte }}\.){3}{{ byte }}')
        then '00000000000000000000ffff'
             || array_to_string(list_transform(string_split({{ addr }}, '.'),
                                               lambda x: lpad(lower(to_hex(cast(x as integer))), 2, '0')), '')
    when regexp_full_match({{ addr }}, '[0-9A-Fa-f:]+') and len(string_split({{ addr }}, '::')) <= 2
        then list_transform([
            case when contains({{ addr }}, '::') then list_concat(
                list_filter(string_split(split_part({{ addr }}, '::', 1), ':'), lambda g: g <> ''),
                list_transform(range(greatest(0, 8
                    - len(list_filter(string_split(split_part({{ addr }}, '::', 1), ':'), lambda g: g <> ''))
                    - len(list_filter(string_split(split_part({{ addr }}, '::', 2), ':'), lambda g: g <> '')))), lambda x: '0'),
                list_filter(string_split(split_part({{ addr }}, '::', 2), ':'), lambda g: g <> ''))
            else string_split({{ addr }}, ':') end
        ], lambda gs: case
            when len(gs) = 8 and list_bool_and(list_transform(gs, lambda g: length(g) between 1 and 4))
                then array_to_string(list_transform(gs, lambda g: lpad(lower(g), 4, '0')), '')
        end)[1]
end
{%- endmacro %}

{#- A stored IP prefix's block (IPv4 /24, IPv6 /40) as its first and last address, 32 hex digits. The length counts in
    the 128-bit space (IPv4 is IPv4-mapped: /24 is /120), rounded down to a whole hex digit, so a length that isn't one
    widens the block (more rows, never fewer). Null for text that is no address with a length. -#}
{% macro prefix_address(prefix) -%}
nullif(split_part(trim({{ prefix }}), '/', 1), '')
{%- endmacro %}

{% macro prefix_length(prefix) -%}
(case when regexp_full_match(split_part(trim({{ prefix }}), '/', 2), '[0-9]{1,3}')
    then cast(split_part(trim({{ prefix }}), '/', 2) as integer) end)
{%- endmacro %}

{% macro block_start(prefix) -%}
(case when {{ prefix_length(prefix) }} is not null then {{ ip_to_hex(prefix_address(prefix)) }} end)
{%- endmacro %}

{% macro block_end(prefix) -%}
{%- set digits -%}
least(32, ({{ prefix_length(prefix) }} + case when contains({{ prefix_address(prefix) }}, '.') then 96 else 0 end) // 4)
{%- endset -%}
(left({{ block_start(prefix) }}, {{ digits }}) || repeat('f', 32 - {{ digits }}))
{%- endmacro %}
