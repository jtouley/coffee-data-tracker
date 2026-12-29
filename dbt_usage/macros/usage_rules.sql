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
