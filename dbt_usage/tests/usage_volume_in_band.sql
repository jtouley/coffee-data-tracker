-- Volume band (warn): a week's events (bots left out) outside 1/volume_band_ratio to volume_band_ratio x the median
-- of the previous band_weeks weeks, once band_min_weeks of them exist: a beacon that stopped sending, or a flood the
-- bot flag missed. Warn only, like the catalog's bands, until 12 weeks of real traffic set the ratio.
{{ config(severity='warn') }}
select week, events, median(before_events) filter (where before_week < week) as median_before
from {{ ref('int_usage_week_before') }}
group by week, events
having count(*) filter (where before_week < week) >= {{ var('band_min_weeks') }}
    and (events > {{ var('volume_band_ratio') }} * median_before
         or events < median_before / {{ var('volume_band_ratio') }})
