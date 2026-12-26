-- One row per roaster an ok probe reached: the newest one (int_site_probes).
select roaster_id, probed_at, final_host, platform
from {{ ref('int_site_probes') }}
where status = 'ok' and probes_back = 1
