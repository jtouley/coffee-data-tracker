-- One row per price event in the public_price_event customers get now, with the columns release_changes compares.
-- None when nothing is served: this build's table gives the columns their types and no row.
select {{ var('compared_columns')['public_price_event'] | join(', ') }}
from {{ ref('public_price_event') }}
where false
{{ and_the_served_rows('public_price_event') }}
