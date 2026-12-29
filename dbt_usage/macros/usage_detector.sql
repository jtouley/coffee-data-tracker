{#- What the detector (tests/search_text_looks_personal.sql) looks for in a search's text. -#}
{% macro looks_like_email(text) -%}
regexp_matches({{ text }}, '\S+@\S+\.\S+')
{%- endmacro %}

{#- A phone number written as one: one run of 7 to 15 digits, digits split by - or . into three groups, a leading +,
    a bracketed area code, or 3-3-4 digits split by spaces. Numbers that merely sit side by side ("gesha 2023 2024")
    don't count. -#}
{% macro looks_like_phone(text) -%}
(regexp_matches({{ text }}, '(^|[^0-9])[0-9]{7,15}([^0-9]|$)')
 or regexp_matches({{ text }}, '(^|[^0-9])[0-9]{2,4}[.-][0-9]{3,4}[.-][0-9]{3,4}([^0-9]|$)')
 or regexp_matches({{ text }}, '\+[0-9][0-9 ().-]{5,}[0-9]')
 or regexp_matches({{ text }}, '\([0-9]{2,4}\) ?[0-9]{3}[ .-]?[0-9]{3,4}')
 or regexp_matches({{ text }}, '(^|[^0-9])[0-9]{3} [0-9]{3} [0-9]{4}([^0-9]|$)'))
{%- endmacro %}

{#- A card number: 13 to 19 digits, with spaces or dashes between groups, that pass the Luhn check (which harvest
    years in a row almost never do). -#}
{% macro looks_like_card(text) -%}
list_bool_or(list_transform(
    list_transform(regexp_extract_all({{ text }}, '[0-9][0-9 -]{11,}[0-9]'), lambda m: regexp_replace(m, '[ -]', '', 'g')),
    lambda d: length(d) between 13 and 19
        and list_sum(list_transform(list_reverse(string_split(d, '')),
            lambda x, i: case
                when i % 2 = 1 then cast(x as integer)
                when cast(x as integer) > 4 then cast(x as integer) * 2 - 9
                else cast(x as integer) * 2
            end)) % 10 = 0
))
{%- endmacro %}
