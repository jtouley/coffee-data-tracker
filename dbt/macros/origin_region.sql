{#-
  The key two spellings of one origin region share when they differ only in case, spacing, hyphens or accents:
  trimmed, runs of whitespace and hyphens made one space, lower case, accents stripped. "Sul de Minas", "Sul De
  Minas" and "Sul-de-Minas" share one; so do "Tarrazu" and "Tarrazú". dim_coffee shows one spelling per key within
  an origin country, and public_origin_regions_are_distinct fails the build when the public table shows two.
-#}
{% macro origin_region_key(col) -%}
strip_accents(lower(regexp_replace(trim({{ col }}), '[\s\-]+', ' ', 'g')))
{%- endmacro %}

{#-
  How many of a region spelling's words break the usual capitalisation of a place name: a word that doesn't start
  with a capital, or a particle (de, del, da, do, la, las, los) after the first word that does. "South America,
  Africa" 0, "south america, africa" 3; "Sierra de Las Minas" 1, "Sierra De Las Minas" 2. dim_coffee uses it to
  choose between spellings of one region that tie on accents and on how many coffees carry them.
-#}
{% macro origin_region_miscapitalised(col) -%}
length(list_filter(list_transform(regexp_extract_all({{ col }}, '\p{L}+'), lambda w, i:
    case
        when i > 1 and lower(w) in ('de', 'del', 'da', 'do', 'la', 'las', 'los') then w <> lower(w)
        else left(w, 1) <> upper(left(w, 1))
    end), lambda x: x))
{%- endmacro %}
