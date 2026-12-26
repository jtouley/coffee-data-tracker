-- Your best recipe per coffee and grinder (grain coffee), and per origin x process across catalog coffees (grain
-- origin_process), for each user. A null grinder_id is the grinder used before equipment was recorded. The best recipe
-- is one shot's: the highest rating (an unrated shot only when none has one), the latest brewed among equal ratings
-- (as in mart_bag), then shot_id, so every best_* column comes from the same shot and the same shots always give the
-- same answer.
with keyed as (
    -- one row per shot and grain it counts in
    select
        'coffee' as grain, coalesce(coffee_id, 'freetext:' || lower(coffee_freetext)) as key,
        coalesce(coffee_title, coffee_freetext) as shot_label, user_id, grinder_id, grinder_name, shot_id, brewed_at,
        rating, grinder_setting, dose_g, yield_g, time_s, brew_ratio
    from {{ ref('fct_shot') }}
    union all by name
    select
        'origin_process' as grain, coalesce(origin_country, '?') || ' / ' || coalesce(process, '?') as key,
        coalesce(origin_country, '?') || ' / ' || coalesce(process, '?') as shot_label, user_id, grinder_id,
        grinder_name, shot_id, brewed_at, rating, grinder_setting, dose_g, yield_g, time_s, brew_ratio
    from {{ ref('fct_shot') }}
    where coffee_id is not null
)
select
    user_id, grinder_id, grinder_name, grain, key,
    -- the newest shot's spelling of it
    arg_max(shot_label, (brewed_at, shot_id, shot_label)) over recipe as label,
    count(*) over recipe as shots,
    {{ covenant_round('avg(rating) over recipe', 2) }} as avg_rating,
    rating as best_rating, grinder_setting as best_grind, dose_g as best_dose_g, yield_g as best_yield_g,
    time_s as best_time_s,
    {{ covenant_round('avg(brew_ratio) over recipe', 2) }} as avg_ratio,
    max(brewed_at) over recipe as last_brewed_at
from keyed
window recipe as (partition by user_id, grinder_id, grain, key)
qualify row_number() over (
        partition by user_id, grinder_id, grain, key order by rating desc nulls last, brewed_at desc, shot_id desc
    ) = 1
