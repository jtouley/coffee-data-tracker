-- One row per build the anomaly bands take as history: the latest build of each run before the one being built, from the
-- last reset on (int_build_marks), at most band_window runs.
select m.build_id, m.run_date
from {{ ref('int_build_marks') }} as m
inner join {{ ref('int_build_run') }} as b on m.run_date < b.run_date
where m.run_date >= coalesce((select max(run_date) from {{ ref('int_build_marks') }} where is_reset), m.run_date)
qualify
    row_number() over (partition by m.run_date order by m.built_at desc, m.build_id desc) = 1
    and dense_rank() over (order by m.run_date desc) <= {{ var('band_window') }}
