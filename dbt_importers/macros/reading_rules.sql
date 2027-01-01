{#- What the importers' contracts call by name (covenant.yaml, rules:). Each only computes from its arguments; every
    pattern is one of the vocabulary's (importer_rules), handed in, but for the few that are punctuation or shape. -#}

{#- A line's parts, split where a label can start (the vocabulary's royal_part_break). -#}
{% macro label_parts(line, part_break) -%}
string_split(regexp_replace({{ line }}, {{ part_break }}, '\1' || chr(31) || '\2', 'g'), chr(31))
{%- endmacro %}

{#- A labelled value without a trailing full stop, semicolon, comma or colon. -#}
{% macro unpunctuated(text) -%}
regexp_replace({{ text }}, '[ .;,:]+$', '')
{%- endmacro %}

{#- The tags that aren't a label. -#}
{% macro unlabelled_lines(text) -%}
list_filter({{ lines(text) }}, lambda t: not contains(t, ':'))
{%- endmacro %}

{#- A name as the catalog keys its varieties: lower case, without spaces and hyphens. -#}
{% macro variety_key(name) -%}
regexp_replace(lower({{ name }}), '[{{ ws_inner() }}-]', '', 'g')
{%- endmacro %}

{#- The catalog's spelling of each variety matched, sorted, once; Java is the island on an Indonesian lot. Null when
    none is left. -#}
{% macro catalog_varieties(matched, names, is_indonesian) -%}
nullif(list_sort(list_distinct(list_filter(
    list_transform({{ matched }}, lambda m: coalesce({{ names }}[{{ variety_key('m') }}], m)),
    lambda v: not ({{ is_indonesian }} and v = 'Java')
))), [])
{%- endmacro %}

{#- Whether an origin or a name speaks of Indonesia, where "Java" is the island. -#}
{% macro names_indonesia(origin, name) -%}
(regexp_matches(coalesce({{ origin }}, '') || ' ' || coalesce({{ name }}, ''), '\bindonesia', 'i')
 or lower({{ strip("coalesce(" ~ origin ~ ", '')") }}) = 'java')
{%- endmacro %}

{#- A text that is a number an integer holds, rounded to a whole one: ASCII digits, a decimal point, a sign and ASCII
    spaces around them allowed. Null for any other text. The pattern decides before anything is cast, so no cast here
    can fail. -#}
{% macro whole_number(text) -%}
(case
    when not regexp_full_match({{ text }}, '[\t-\r ]*[+-]?(?:0*[0-9]{1,10}(?:\.[0-9]*)?|\.[0-9]+)[\t-\r ]*') then null
    when cast({{ text }} as bigint) between -2147483648 and 2147483647 then cast({{ text }} as integer)
end)
{%- endmacro %}

{#- A figure of metres with its thousands separators taken out; null for text that is none. -#}
{% macro metres(text) -%}
{{ whole_number("replace(replace(" ~ text ~ ", ',', ''), '.', '')") }}
{%- endmacro %}

{#- Whether two ends of an altitude are one that coffee grows at, the lower first. -#}
{% macro altitude_fits(lo, hi) -%}
({{ lo }} between 300 and 3000 and {{ hi }} between 300 and 3000 and {{ lo }} <= {{ hi }})
{%- endmacro %}

{#- Whether a lone "may" stands where only a month can: what leads up to it in the match. -#}
{% macro month_context(lead) -%}
regexp_matches({{ lead }}, '[:\-–]|\b(?:in|from)\b', 'i')
{%- endmacro %}

{#- The first " - "-separated part of a name, without its packaging, that has a grower's word; null when none. -#}
{% macro first_grower_part(name, packaging, micromill, washing_station, cooperative, farm) -%}
list_filter(
    list_transform(
        string_split(coalesce({{ name }}, ''), ' - '),
        lambda part: {{ strip("regexp_replace(part, " ~ packaging ~ ", '', 'i')") }}
    ),
    lambda part: regexp_matches(part, {{ micromill }}, 'i') or regexp_matches(part, {{ washing_station }}, 'i')
        or regexp_matches(part, {{ cooperative }}, 'i') or regexp_matches(part, {{ farm }}, 'i')
)[1]
{%- endmacro %}

{#- The modeled certifications among three, each by whether it is claimed (or marked absent); null when none. -#}
{% macro certification_list(organic, fair_trade, rainforest) -%}
nullif(list_filter(
    [case when {{ organic }} then 'organic' end, case when {{ fair_trade }} then 'fair_trade' end,
        case when {{ rainforest }} then 'rainforest_alliance' end],
    lambda x: x is not null
), [])
{%- endmacro %}

{#- The lot number a title gives: null for none, two, or a year. -#}
{% macro title_lot_number(title, lot, year) -%}
(case
    when list_bool_or(list_transform(regexp_extract_all({{ title }}, {{ lot }}, 1, 'i'),
        lambda v: regexp_matches(v, {{ year }}))) then null
    else {{ one_value("regexp_extract_all(" ~ title ~ ", " ~ lot ~ ", 1, 'i')") }}
end)
{%- endmacro %}

{#- The title's parts that name a warehouse, each with the name. -#}
{% macro warehouse_parts(title, title_parts, warehouse) -%}
list_transform(
    list_filter(
        list_transform(regexp_split_to_array({{ title }}, {{ title_parts }}), lambda part: {{ strip('part') }}),
        lambda part: regexp_matches(part, {{ warehouse }}, 'i')
    ),
    lambda part: {
        'part': part,
        'name': {{ strip("coalesce(nullif(regexp_extract(part, " ~ warehouse ~ ", 1, 'i'), ''), "
            ~ "regexp_extract(part, " ~ warehouse ~ ", 2, 'i'))") }}
    }
)
{%- endmacro %}

{#- The warehouse the title's parts and the labels agree on; null when a title part is no name or negates one. -#}
{% macro agreed_warehouse(found, labels, not_a_name, negated) -%}
(case
    when list_bool_or(list_transform({{ found }},
        lambda w: regexp_matches(w.name, {{ not_a_name }}, 'i') or regexp_matches(w.part, {{ negated }}, 'i')))
        then null
    else {{ one_value("list_concat(list_transform(" ~ found ~ ", lambda w: w.name), " ~ labels ~ ")") }}
end)
{%- endmacro %}

{#- Each labelled origin's country, '?' for one the catalog doesn't know, once. -#}
{% macro labelled_countries(labels, country_of) -%}
list_distinct(list_transform({{ labels }}, lambda v: coalesce({{ country_of }}[lower({{ strip('v') }})], '?')))
{%- endmacro %}

{#- Whether a text has a word, as a word of its own. -#}
{% macro has_word(text, word) -%}
regexp_matches({{ text }}, '\b' || regexp_escape({{ word }}) || '\b', 'i')
{%- endmacro %}

{#- The tags that are a process word or two and nothing else. -#}
{% macro process_tags(tags, anaerobic, honey, natural, washed) -%}
list_filter(
    {{ tags }},
    lambda t: {{ process_kind('t', anaerobic, honey, natural, washed) }} is not null
    and len(string_split_regex({{ strip('t') }}, '{{ ws() }}+')) <= 3
)
{%- endmacro %}

{#- Each text's process, '?' where one names none or several, once. -#}
{% macro process_kinds_of(texts, anaerobic, honey, natural, washed) -%}
list_distinct(list_transform({{ texts }}, lambda v: coalesce({{ process_kind('v', anaerobic, honey, natural, washed) }}, '?')))
{%- endmacro %}

{#- Every variety matched in any of the labels. -#}
{% macro variety_matches(labels, varietal) -%}
flatten(list_transform({{ labels }}, lambda v: regexp_extract_all(v, {{ varietal }}, 1, 'i')))
{%- endmacro %}

{#- Whether a label names a variety the catalog doesn't know: none matched, or words left over. -#}
{% macro variety_unknown(labels, varietal, filler) -%}
list_bool_or(list_transform({{ labels }}, lambda v:
    len(regexp_extract_all(v, {{ varietal }}, 1, 'i')) = 0
    or regexp_replace(regexp_replace(v, {{ varietal }}, '\2', 'gi'), {{ filler }}, '', 'gi') != ''))
{%- endmacro %}

{% macro any_matches(texts, pattern, other) -%}
list_bool_or(list_transform({{ texts }}, lambda t: regexp_matches(t, {{ pattern }}, 'i') or regexp_matches(t, {{ other }}, 'i')))
{%- endmacro %}

{% macro any_has(texts, pattern) -%}
list_bool_or(list_transform({{ texts }}, lambda t: regexp_matches(t, {{ pattern }})))
{%- endmacro %}

{#- Whether a certification label holds words no modeled certification and no filler covers. -#}
{% macro unknown_certification(labels, fto, organic, fair_trade, rainforest, filler) -%}
list_bool_or(list_transform({{ labels }}, lambda v: regexp_replace(
    regexp_replace(regexp_replace(regexp_replace(regexp_replace(
        v, {{ fto }}, '', 'g'), {{ organic }}, '', 'gi'), {{ fair_trade }}, '', 'gi'), {{ rainforest }}, '', 'gi'),
    {{ filler }}, '', 'gi'
) != ''))
{%- endmacro %}

{#- Whether a certification is claimed: by a label, by a tag that is it and nothing else, or by the title. -#}
{% macro claimed(labels, tags, title, pattern) -%}
(list_bool_or(list_transform({{ labels }}, lambda v: regexp_matches(v, {{ pattern }}, 'i')))
 or list_bool_or(list_transform({{ tags }}, lambda t: regexp_full_match(t, '{{ ws() }}*(?:' || {{ pattern }} || '){{ ws() }}*', 'i')))
 or regexp_matches({{ title }}, {{ pattern }}, 'i'))
{%- endmacro %}

{#- The process words of a name, as written, in order. -#}
{% macro stated_process(name, anaerobic, honey, natural, washed) -%}
nullif(array_to_string(regexp_extract_all(
    {{ name }}, '(?:' || {{ anaerobic }} || ')|(?:' || {{ honey }} || ')|(?:' || {{ natural }} || ')|(?:' || {{ washed }} || ')', 0, 'i'
), ' '), '')
{%- endmacro %}

{#- A name's grade and preparation words, each in one form. -#}
{% macro grade_forms(found) -%}
list_transform({{ found }}, lambda g: case
    when regexp_matches(g, '^(?i:grade) ') then 'G' || right(g, 1)
    when regexp_matches(g, '^EP ?10$') then 'EP10'
    when regexp_matches(g, '^[A-Z0-9]+$') then g
    else upper(g[1]) || lower(g[2:])
end)
{%- endmacro %}

{#- A screen size range, when there is exactly one; never two adjacent sizes from 18 up ("19/20" reads as a crop
    year). -#}
{% macro screen_range(numbers) -%}
(case
    when len({{ numbers }}) = 1
        and regexp_matches({{ numbers }}[1], '^\d{1,2}/\d{1,2}$')
        and split_part({{ numbers }}[1], '/', 1)::int between 12 and 20
        and split_part({{ numbers }}[1], '/', 2)::int between 12 and 20
        and split_part({{ numbers }}[1], '/', 2)::int - split_part({{ numbers }}[1], '/', 1)::int between 1 and 4
        and not (split_part({{ numbers }}[1], '/', 1)::int >= 18
            and split_part({{ numbers }}[1], '/', 2)::int - split_part({{ numbers }}[1], '/', 1)::int = 1)
        then {{ numbers }}[1]
end)
{%- endmacro %}

{#- Whether a name calls a farm after the region, so that the word names no place. -#}
{% macro farm_named(name, farm_word, region) -%}
regexp_matches({{ name }}, {{ farm_word }} || regexp_escape({{ region }}), 'i')
{%- endmacro %}

{#- Each grade word once, in the order first read. -#}
{% macro first_of_each(words) -%}
nullif(list_transform(
    list_filter(range(1, len({{ words }}) + 1), lambda i: list_position({{ words }}, {{ words }}[i]) = i),
    lambda i: {{ words }}[i]
), [])
{%- endmacro %}

{#- A figure of metres with its thousands commas taken out, as Royal's labels write it. -#}
{% macro comma_metres(text) -%}
{{ whole_number("replace(" ~ text ~ ", ',', '')") }}
{%- endmacro %}

{#- The processes the title and the process tags name between them, once. -#}
{% macro free_kinds(title, tags, anaerobic, honey, natural, washed) -%}
list_distinct(list_filter(
    list_transform(list_concat([{{ title }}], {{ tags }}), lambda v: {{ process_kind('v', anaerobic, honey, natural, washed) }}),
    lambda k: k is not null
))
{%- endmacro %}
