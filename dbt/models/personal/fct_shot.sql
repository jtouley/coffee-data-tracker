-- One row per current shot, with its bag, grinder and catalog coffee. A grind setting only means something on
-- its own grinder; grind_position (0 to 1 along the dial) is a rough comparison across grinders.
with shots as (
    select
        s.shot_id, {{ canonical_coffee_id('coalesce(s.coffee_id, b.coffee_id)') }} as coffee_id,
        coalesce(s.coffee_freetext, b.coffee_freetext) as coffee_freetext,
        coalesce(s.roast_date, b.roast_date) as roast_date
    from {{ ref('stg_shots') }} as s
    left join {{ ref('stg_bags') }} as b on b.bag_id = s.bag_id and b.user_id = s.user_id
)
select
    -- The shot's own values are kept too (shot_*), so the app can start from this export without taking the bag's
    -- coffee and roast date into a shot that didn't have them.
    s.coffee_id as shot_coffee_id, s.coffee_freetext as shot_coffee_freetext, s.roast_date as shot_roast_date,
    s.shot_id, s.logged_at, s.brewed_at, v.coffee_id, v.coffee_freetext, v.roast_date, s.grinder_setting, s.dose_g,
    s.yield_g, s.time_s, s.water_temp_c, s.brew_method, s.rating, s.taste, s.is_milk_drink, s.notes, s.user_id,
    s.grinder_id, s.machine_id, s.basket_id, s.bag_id, s.source,
    {{ covenant_round('s.yield_g / nullif(s.dose_g, 0)', 2) }} as brew_ratio,
    date_diff('day', v.roast_date, cast(s.brewed_at as date)) as days_off_roast,
    case when s.time_s < 25 then 'fast' when s.time_s <= 32 then 'target' else 'slow' end as extraction_time_bucket,
    g.name as grinder_name,
    {{ covenant_round(
        '(s.grinder_setting - g.scale_min) / nullif(g.scale_max - g.scale_min, 0)', 3
    ) }} as grind_position,
    c.roaster_id, c.roaster_name, c.title as coffee_title, c.origin_country, c.process, c.roast_level
from {{ ref('stg_shots') }} as s
inner join shots as v on v.shot_id = s.shot_id
left join {{ ref('dim_equipment') }} as g on g.equipment_id = s.grinder_id and g.user_id = s.user_id
left join {{ ref('dim_coffee') }} as c on c.coffee_id = v.coffee_id
