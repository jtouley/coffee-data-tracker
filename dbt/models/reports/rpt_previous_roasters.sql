-- One row per roaster in the public_roaster customers get now, with the columns release_changes compares (macro previous_release;
-- none when nothing is served).
-- depends_on: {{ ref('public_roaster') }}
{{ previous_release('public_roaster') }}
