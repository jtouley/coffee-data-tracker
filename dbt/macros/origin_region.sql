{#-
  The key two spellings of one origin region share when they differ only in case, spacing, hyphens or accents:
  trimmed, runs of whitespace and hyphens made one space, lower case, accents stripped. "Sul de Minas", "Sul De
  Minas" and "Sul-de-Minas" share one; so do "Tarrazu" and "Tarrazú". dim_coffee shows one spelling per key within
  an origin country, and public_origin_regions_are_distinct fails the build when the public table shows two.
-#}
{% macro origin_region_key(col) -%}
strip_accents(lower(regexp_replace(trim({{ col }}), '[\s\-]+', ' ', 'g')))
{%- endmacro %}
