-- One row per roaster of the registry: its city as picked, and tidied. The tidying is deterministic, one step after
-- another: surrounding whitespace trimmed and inner runs collapsed; a trailing ", USA" (US, United States) and a
-- trailing state ("Detroit, MI", "Detroit MI", "Detroit, Michigan": the roaster's own state only, its code or its
-- name, after a comma or a space) stripped; a name all in capitals or all in lower case put in title case (WACO is
-- Waco; McKinney stays as written); "St " read as "St. ". Empty text is null.
select
    r.roaster_id, r.city_raw, r.state,
    nullif(regexp_replace(trim(r.city_raw), '\s+', ' ', 'g'), '') as city_spaced,
    regexp_replace(city_spaced, '(?i),\s*(usa|us|u\.s\.a?\.?|united states( of america)?)$', '')
        as city_without_country,
    nullif(trim(case
        when st.name is null then city_without_country
        else regexp_replace(
                regexp_replace(city_without_country, '(,\s*|\s+)' || r.state || '\.?$', ''),
                '(?i)(,\s*|\s+)' || st.name || '$', ''
            )
    end), '') as city_without_state,
    regexp_replace(
        case
            when city_without_state in (
                    upper(city_without_state), lower(city_without_state)
                )
                then array_to_string(
                        list_transform(
                            string_split(city_without_state, ' '), lambda w: upper(w[1]) || lower(w[2:])
                        ), ' '
                    )
            else city_without_state
        end, '(^| )(St|Ste) ', '\1\2. ', 'g'
    ) as city_tidied,
    {{ city_key('city_tidied') }} as city_key
from {{ ref('int_registry_picked') }} as r
left join {{ ref('usps_states') }} as st on st.code = r.state
