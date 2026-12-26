-- One row per recorded build, and whether it passed: its 'pass' verdict and no failed or errored node. This is the
-- one definition of a passing build (quality.builds() applies the same rule; tests/test_quality.py checks they
-- agree). Builds are ordered by built_at, then build_id. A draft build (kind draft) that was never served is left
-- out until it is published (serving_log), so it is never the volume baseline or part of the anomaly bands' history
-- (quality.unpublished_drafts, the same rule).
select
    b.build_id, min(b.run_date) as run_date, max(b.built_at) as built_at,
    bool_or(b.kind = 'build' and b.status = 'pass')
    and bool_or(b.status in ('error', 'fail')) is not true as passed
from {{ ref('base_builds') }} as b
where b.build_id is not null
group by b.build_id
having
    bool_or(b.kind = 'draft') is not true
    or exists (select 1 from {{ ref('base_serving_log') }} as l where l.build_id = b.build_id)
