-- The probes that say something about a site. One whose robots.txt didn't answer, or that a pause stopped (http_429,
-- http_430, pause_<code>: discover._refused), is no answer: it doesn't count as probed, so the next probe run tries
-- the roaster again. probes_back: 1 for the newest of the roaster's ok probes, and for the newest of its others; a tie in
-- time goes by the values, so the same lake always builds the same table.
select
    roaster_id, probed_at, status, final_host, platform,
    row_number() over (
        partition by roaster_id, status = 'ok' order by probed_at desc, status asc, final_host asc, platform asc
    ) as probes_back
from {{ ref('stg_probes') }}
where status not in ('robots_unavailable', 'http_429', 'http_430') and not starts_with(status, 'pause_')
