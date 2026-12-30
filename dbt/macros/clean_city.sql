{#- A roaster's city, cleaned before it is served: stg_registry calls clean_cities once, so dim_roaster, public_roaster
    and the site's city labels and search read the same name. The measured rule and its numbers are in
    eval/locations/README.md. Plain SQL only (no ref(), var() or other dbt context): eval/locations renders this file
    with jinja2 to score it. -#}

{#- The text a match compares: lower case, accents and punctuation (. ' ʻ ’) dropped, hyphens, commas and slashes as
    spaces, Saint/Sainte/Mount/Fort as St/Ste/Mt/Ft, then every space dropped. "St. Louis", "Saint Louis" and
    "st louis" are one key; so are "Mt Pleasant" and "Mount Pleasant", and "Du Bois" and "DuBois". -#}
{% macro city_key(x) -%}
trim(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(
    lower(strip_accents({{ x }})), '[.''ʻ’]', '', 'g'), '[-,/]', ' ', 'g'), '\bsaint\b', 'st', 'g'),
    '\bsainte\b', 'ste', 'g'), '\bmount\b', 'mt', 'g'), '\bfort\b', 'ft', 'g'), '\s+', '', 'g'))
{%- endmacro %}

{#- `rel` has roaster_id, city and state (the USPS code, macro usps_state); `places` is the seed us_places (state,
    name: the Census Gazetteer's places), `states` the seed usps_states. One row per roaster of `rel`: city_raw (as
    picked), city (cleaned) and city_match (how):
      1. Deterministic tidying, always: surrounding whitespace trimmed and inner runs collapsed; a trailing ", USA"
         (US, United States) and a trailing state ("Detroit, MI", "Detroit MI", "Detroit, Michigan": the roaster's own
         state only, its code or its name, after a comma or a space) stripped; a name all in capitals or all in
         lower case put in title case (WACO is Waco; McKinney stays as written); "St " read as "St. ". Empty text
         is null (city_match 'empty').
      2. exact: the key (city_key) equals one Gazetteer place's in the roaster's state: the Gazetteer's spelling
         (Saint Louis, MO is St. Louis; Mt Pleasant, SC is Mount Pleasant). When the tidied name has letters the
         Gazetteer's lacks (Kapaʻa against Kapaa) the tidied name is kept. Several places with that key: the tidied
         name is kept (exact_ambiguous).
      3. fuzzy, only when fuzzy_min is given (dbt var city_fuzzy_min; off by default): no exact match, and exactly one
         place in the roaster's state has a Jaro-Winkler similarity to the key of at least fuzzy_min: that place's
         spelling. Two or more: abstain. Off because, on the served release, it was wrong more often than right at
         every threshold tried (eval/locations/README.md: Havertown read as Shavertown, Boise as Boise City).
      4. none: the tidied name. Never a place in another state: a roaster's city is only matched within its state,
         and a roaster with no state is tidied only. -#}
{% macro clean_cities(rel, places, states, fuzzy_min) -%}
with spaced as (
    select r.roaster_id, r.city as city_raw, r.state, st.name as state_name,
           nullif(regexp_replace(trim(r.city), '\s+', ' ', 'g'), '') as t
    from {{ rel }} r left join {{ states }} st on st.code = r.state
),
unsuffixed as (
    select *, nullif(trim(case
               when state_name is null then t0
               else regexp_replace(regexp_replace(t0, '(,\s*|\s+)' || state || '\.?$', ''),
                                   '(?i)(,\s*|\s+)' || state_name || '$', '')
           end), '') as t1
    from (select *, regexp_replace(t, '(?i),\s*(usa|us|u\.s\.a?\.?|united states( of america)?)$', '') as t0 from spaced)
),
cased as (
    select *, regexp_replace(
               case when t1 = upper(t1) or t1 = lower(t1)
                    then array_to_string(list_transform(string_split(t1, ' '), lambda w: upper(w[1]) || lower(w[2:])), ' ')
                    else t1 end,
               '(^| )(St|Ste) ', '\1\2. ', 'g') as tidy
    from unsuffixed
),
keyed as (select *, {{ city_key('tidy') }} as k from cased),
exact as (
    select t.roaster_id, count(distinct p.name) as n, min(p.name) as name
    from keyed t join {{ places }} p on p.state = t.state and {{ city_key('p.name') }} = t.k
    group by t.roaster_id
),
fuzzy as (
    {%- if fuzzy_min is none %}
    select null::varchar as roaster_id, 0 as n, null::varchar as name, null::double as similarity where false
    {%- else %}
    select t.roaster_id, count(distinct p.name) as n, min(p.name) as name,
           max(jaro_winkler_similarity(t.k, {{ city_key('p.name') }})) as similarity
    from keyed t join {{ places }} p on p.state = t.state
    where t.roaster_id not in (select roaster_id from exact)
      and jaro_winkler_similarity(t.k, {{ city_key('p.name') }}) >= {{ fuzzy_min }}
    group by t.roaster_id
    {%- endif %}
)
select k.roaster_id, k.city_raw,
       case when k.tidy is null then null
            when e.n = 1 and regexp_matches(k.tidy, '[^\x00-\x7F]') and not regexp_matches(e.name, '[^\x00-\x7F]')
                 then k.tidy
            when e.n = 1 then e.name
            when e.n > 1 then k.tidy
            when f.n = 1 then f.name
            else k.tidy end as city,
       case when k.tidy is null then 'empty'
            when e.n = 1 then 'exact'
            when e.n > 1 then 'exact_ambiguous'
            when f.n = 1 then 'fuzzy'
            else 'none' end as city_match,
       f.similarity as city_similarity
from keyed k left join exact e using (roaster_id) left join fuzzy f using (roaster_id)
{%- endmacro %}
