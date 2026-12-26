-- One row per roaster an ok probe reached: the newest one. A tie in time goes by the values, so the same lake always
-- builds the same table.
select roaster_id, probed_at, final_host, platform
from {{ ref('int_site_probes') }}
where status = 'ok'
qualify row_number() over (partition by roaster_id order by probed_at desc, final_host asc, platform asc) = 1
