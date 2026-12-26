-- One row per bag, per user: how many shots it took, the best one, and how many days off roast the first and last
-- shots were. The best shot is the highest rated (an unrated one only when none has a rating), the latest among equal
-- ratings, then shot_id, as in mart_dial_in. Personal: private marts only.
with bags as (
    select
        user_id, bag_id, {{ canonical_coffee_id('coffee_id') }} as store_coffee_id, coffee_freetext, roast_date,
        opened_on, finished_on, photo_id
    from {{ ref('stg_bags') }}
),
best_shot as (
    -- one row per bag: its best shot, beside what all its shots say together
    select
        user_id, bag_id, shot_id as best_shot_id, rating as best_rating,
        count(*) over bag as shot_count,
        count(*) filter (where extraction_time_bucket = 'target') over bag as shots_in_window,
        min(brewed_at) over bag as first_shot_at,
        max(brewed_at) over bag as last_shot_at,
        {{ covenant_round('avg(rating) over bag', 2) }} as avg_rating,
        {{ covenant_round('avg(time_s) over bag', 1) }} as avg_time_s
    from {{ ref('fct_shot') }}
    where bag_id is not null
    window bag as (partition by user_id, bag_id)
    qualify row_number() over (
            partition by user_id, bag_id order by rating desc nulls last, brewed_at desc, shot_id desc
        ) = 1
)
select
    b.user_id, b.bag_id, b.store_coffee_id as coffee_id, b.coffee_freetext, c.title as coffee_title, c.roaster_name,
    b.roast_date, b.opened_on, b.finished_on, b.photo_id is not null as has_photo,
    coalesce(p.shot_count, 0) as shot_count, p.shots_in_window, p.best_shot_id, p.best_rating, p.avg_rating,
    p.avg_time_s, p.first_shot_at, p.last_shot_at,
    date_diff('day', b.roast_date, cast(p.first_shot_at as date)) as days_off_roast_first,
    date_diff('day', b.roast_date, cast(p.last_shot_at as date)) as days_off_roast_last
from bags as b
left join best_shot as p on p.bag_id = b.bag_id and p.user_id = b.user_id
left join {{ ref('dim_coffee') }} as c on c.coffee_id = b.store_coffee_id
