-- One row per price event in the public_price_event customers get now, with the columns release_changes compares (macro previous_release;
-- none when nothing is served).
-- depends_on: {{ ref('public_price_event') }}
{{ previous_release('public_price_event') }}
