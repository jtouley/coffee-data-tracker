-- One row per roaster the lake has a fetch of: its last runs, counted as runs and not as attempts (int_roaster_runs).
select
    roaster_id,
    count(*) filter (where runs_back <= {{ var('max_failures') }}) as recent_runs,
    count(*) filter (where runs_back <= {{ var('max_failures') }} and not ok) as recent_failures,
    max(last_at) as last_fetch,
    -- history: it only ever moves earlier. The canonical id of a store goes by it (dec_host_groups)
    min(run_date) filter (where read_catalog) as first_catalog_run
from {{ ref('int_roaster_runs') }}
group by roaster_id
