-- One row per roaster probed: its newest answer (int_site_probes), ok or not. A tie in time goes by the values, so the
-- same lake always builds the same table.
select roaster_id, probed_at, status
from {{ ref('int_site_probes') }}
qualify row_number() over (
    partition by roaster_id order by probed_at desc, status asc, final_host asc, platform asc
) = 1
