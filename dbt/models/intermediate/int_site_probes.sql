-- The probes that say something about a site. One whose robots.txt didn't answer, or that a pause stopped (http_429,
-- http_430, pause_<code>: discover._refused), is no answer: it doesn't count as probed, so the next probe run tries
-- the roaster again.
select roaster_id, probed_at, status, final_host, platform
from {{ ref('stg_probes') }}
where status not in ('robots_unavailable', 'http_429', 'http_430') and not starts_with(status, 'pause_')
