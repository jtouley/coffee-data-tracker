-- Volume band (warn): a roaster's week of click-outs above roaster_band_ratio x the median of its previous
-- band_weeks weeks, and above roaster_band_floor, may be a roaster inflating its own clicks (design section 4);
-- numbers are directional. Warn only: it becomes an error once 12 weeks of real clicks show how far an honest
-- roaster's week moves.
{{ config(severity='warn') }}
select week, roaster_id, clicks as click_outs, median(before_clicks) filter (where before_week < week) as median_before
from {{ ref('int_usage_roaster_week_before') }}
group by week, roaster_id, clicks
having clicks > {{ var('roaster_band_floor') }}
    and clicks > {{ var('roaster_band_ratio') }} * coalesce(median_before, 0)
