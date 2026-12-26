-- One row per earlier build a build can be compared with (int_past_builds, up to the run being built), and whether the
-- anomaly bands' history starts again at it: it was let through with --accept-volume-change (metric
-- accepted_volume_change), or it was the first to see a new accept override (accepted_overrides went up).
select
    p.build_id, p.run_date, p.built_at,
    max(r.value) filter (where r.unique_id = 'accepted_overrides') as accepted_overrides,
    coalesce(max(r.value) filter (where r.unique_id = 'accepted_volume_change') > 0, false)
    -- overrides are only ever appended, so the most seen before is the one just before
    or coalesce(accepted_overrides > max(accepted_overrides) over (
        order by p.built_at, p.build_id rows between unbounded preceding and 1 preceding
    ), false) as is_reset
from {{ ref('int_past_builds') }} as p
inner join {{ ref('int_build_run') }} as b on p.run_date <= b.run_date
left join {{ ref('base_builds') }} as r on r.build_id = p.build_id and r.kind = 'metric'
group by p.build_id, p.run_date, p.built_at
