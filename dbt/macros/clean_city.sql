{#- How a roaster's city is read, so that dim_roaster, public_roaster and the site's city labels and search show the same
    name: int_city_tidied tidies it, int_city_exact and int_city_fuzzy find it among the Census Gazetteer's places of
    the roaster's state (int_place_names, int_place_keys, int_city_candidates), and int_registry decides. The measured rule and its numbers
    are in eval/locations/README.md. -#}

{#- The text a match compares: lower case, accents and punctuation (. ' ʻ ’) dropped, hyphens, commas and slashes as
    spaces, Saint/Sainte/Mount/Fort as St/Ste/Mt/Ft, then every space dropped. "St. Louis", "Saint Louis" and
    "st louis" are one key; so are "Mt Pleasant" and "Mount Pleasant", and "Du Bois" and "DuBois". -#}
{% macro city_key(x) -%}
trim(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(
    lower(strip_accents({{ x }})), '[.''ʻ’]', '', 'g'), '[-,/]', ' ', 'g'), '\bsaint\b', 'st', 'g'),
    '\bsainte\b', 'ste', 'g'), '\bmount\b', 'mt', 'g'), '\bfort\b', 'ft', 'g'), '\s+', '', 'g'))
{%- endmacro %}
