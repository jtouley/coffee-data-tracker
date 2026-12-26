-- Every roaster the registry knows (int_registry_picked), with its city cleaned here, the one place it is, so
-- dim_roaster, both public tables, the site and the app read the same values.
-- The city is the one Gazetteer place of its state that its key names, spelled as the Gazetteer does, or, only with
-- var city_fuzzy_min, the one place spelled much like it; else the tidied name. When the tidied name has letters the
-- Gazetteer's lacks (Kapaʻa against Kapaa), or several places share its key, the tidied name is kept.
select
    r.roaster_id, r.name_raw as roaster_name,
    case
        when e.places = 1
            and regexp_matches(c.city_tidied, '[^\x00-\x7F]') and not regexp_matches(e.place, '[^\x00-\x7F]')
            then c.city_tidied
        when e.places = 1 then e.place
        when e.places is null and f.places = 1 then f.place
        else c.city_tidied
    end as city,
    r.state_raw, r.state, r.locations, r.opted_out, r.sources, r.is_publishable, r.seed_host, r.seed_platform,
    r.seed_probed, r.country, r.alias_of, r.first_added, r.opted_out_at, c.city_raw,
    case
        when c.city_tidied is null then 'empty'
        when e.places = 1 then 'exact'
        when e.places > 1 then 'exact_ambiguous'
        when f.places = 1 then 'fuzzy'
        else 'none'
    end as city_match
from {{ ref('int_registry_picked') }} as r
inner join {{ ref('int_city_tidied') }} as c on c.roaster_id = r.roaster_id
left join {{ ref('int_city_exact') }} as e on e.roaster_id = r.roaster_id
left join {{ ref('int_city_fuzzy') }} as f on f.roaster_id = r.roaster_id
