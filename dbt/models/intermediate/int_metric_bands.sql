-- One row per metric the bands' history recorded (mart_build_profile of int_band_builds' builds): in how many builds, its
-- median there, and its median absolute deviation from that median (mad).
with recorded as (
    select r.unique_id as metric, r.value, median(r.value) over (partition by r.unique_id) as median_value
    from {{ ref('base_builds') }} as r
    inner join {{ ref('int_band_builds') }} as h on h.build_id = r.build_id
    where r.kind = 'metric'
)
select
    metric, count(*) as builds, min(median_value) as median_value, median(abs(value - median_value)) as mad
from recorded
group by metric
