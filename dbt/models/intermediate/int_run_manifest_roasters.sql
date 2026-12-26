-- One row per run and roaster that a manifest of the run lists. A roaster can be in several of a run's manifests (a
-- resume, a retry): full_run says whether a full one lists it, and status and adapter are the latest one's that gives
-- them (ties by the manifest id and then the value, so the pick never depends on the order rows are read).
select
    run_date, roaster_id, min(started_at) as started_at, bool_or(mode = 'full') is true as full_run,
    arg_max(status, (started_at, manifest_id, status)) as status,
    arg_max(adapter, (started_at, manifest_id, adapter)) as adapter
from {{ ref('stg_run_manifests') }}
group by run_date, roaster_id
