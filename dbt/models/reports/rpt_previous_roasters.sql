-- One row per roaster in the public_roaster customers get now, with the columns release_changes compares.
-- None when nothing is served: this build's table gives the columns their types and no row.
select {{ var('compared_columns')['public_roaster'] | join(', ') }}
from {{ ref('public_roaster') }}
where false
{{ and_the_served_rows('public_roaster') }}
