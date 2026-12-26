-- One row per recorded build, and whether it passed: its 'pass' verdict and no failed or errored node. This is the
-- one definition of a passing build: quality.builds() runs this file. Builds are ordered by built_at, then build_id.
select
    build_id, min(run_date) as run_date, max(built_at) as built_at,
    bool_or(kind = 'build' and status = 'pass') and bool_or(status in ('error', 'fail')) is not true as passed,
    bool_or(kind = 'draft') is true as is_draft,
    min(unique_id) filter (where kind = 'draft') as draft_id
from {{ ref('base_builds') }}
where build_id is not null
group by build_id
