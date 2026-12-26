-- One row per coffee in the public_coffee customers get now, with the columns release_changes compares (macro previous_release;
-- none when nothing is served).
-- depends_on: {{ ref('public_coffee') }}
{{ previous_release('public_coffee') }}
