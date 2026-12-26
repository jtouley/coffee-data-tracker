-- One row per build a later one is compared with (the volume baseline, the anomaly bands' history): it passed, and if
-- it is a draft (`build --draft`) it has been published. quality.unpublished_drafts holds the same back from rollback.
select b.build_id, b.run_date, b.built_at
from {{ ref('stg_builds') }} as b
where b.passed
    and (not b.is_draft or exists (select 1 from {{ ref('base_serving_log') }} as l where l.build_id = b.build_id))
