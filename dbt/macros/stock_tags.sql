{#- What a store's tags say of whether a product can be bought now. `tags`: a VARCHAR[] (null: neither). -#}

{#- Sold before it ships: a preorder, presale or upcoming tag, unless a ship date beside it (for example
    preorder-ship-date:2026-11-05) has passed by `run_date`, when the tag is left over. -#}
{% macro is_preorder(tags, run_date) -%}
(coalesce(list_bool_or(list_transform({{ tags }}, lambda t:
    regexp_matches(lower(t), '\bpre[-_ ]?(order|sale)|\bupcoming\b|coming[-_ ]soon'))), false)
 and not coalesce(list_bool_or(list_transform({{ tags }}, lambda t: try_cast(nullif(regexp_extract(
    lower(t), 'ship[-_ ]?date\W*(\d{4}-\d{2}-\d{2})', 1), '') as date) < {{ run_date }})), false))
{%- endmacro %}

{#- The roaster's back catalog, not a coffee that is out for now: an archive, discontinued or past-offering tag. -#}
{% macro is_past_offering(tags) -%}
coalesce(list_bool_or(list_transform({{ tags }}, lambda t:
    regexp_matches(lower(t), 'archive|discontinued|past[-_ ]offering'))), false)
{%- endmacro %}
