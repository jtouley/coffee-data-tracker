-- One row per coffee in the public_coffee customers get now, with the columns release_changes compares.
-- None when nothing is served: this build's table gives the columns their types and no row.
select {{ var('compared_columns')['public_coffee'] | join(', ') }}
from {{ ref('public_coffee') }}
where false
{{ and_the_served_rows('public_coffee') }}
