{#- The first of `types` that `x` names: each is a whole word or phrase, singular or plural ("drink mix" matches "Drink
    Mixes", "nuts" matches "Nut", "glasses" matches "Glass"; "nuts" doesn't match "Peanuts"). Null when it names none. -#}
{% macro named_type(x, types) -%}
list_filter({{ types }}, lambda t: regexp_matches(lower({{ x }}), '\b(' || t
    || case when t like '%es' then '|' || left(t, length(t) - 2) else '' end
    || case when t like '%s' and t not like '%ss' then '|' || left(t, length(t) - 1) else '' end
    || ')(e?s)?\b'))[1]
{%- endmacro %}
