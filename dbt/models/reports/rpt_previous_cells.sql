-- One row per market cell in the public_market_weekly customers get now, with the columns release_changes compares (macro previous_release;
-- none when nothing is served).
-- depends_on: {{ ref('public_market_weekly') }}
{{ previous_release('public_market_weekly') }}
