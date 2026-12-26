-- One row per roaster probed: its newest answer, ok or not (int_site_probes: the newer of its newest ok probe and its
-- newest other one; of two in one second, the first by status).
select roaster_id, probed_at, status
from {{ ref('int_site_probes') }}
where probes_back = 1
qualify row_number() over (partition by roaster_id order by probed_at desc, status asc) = 1
