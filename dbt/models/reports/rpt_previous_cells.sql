-- One row per market cell in the public_market_weekly customers get now, with the columns release_changes compares.
-- None when nothing is served: this build's table gives the columns their types and no row.
select {{ var('compared_columns')['public_market_weekly'] | join(', ') }}
from {{ ref('public_market_weekly') }}
where false
{{ and_the_served_rows('public_market_weekly') }}
