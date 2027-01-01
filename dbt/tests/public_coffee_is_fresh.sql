-- The refs below sit inside a var check, so dbt would see them only when the build's vars are set; this line
-- declares them whatever the vars (docs/dbt/CONVENTION.md, section 5). The test itself is unchanged.
-- depends_on: {{ ref('public_coffee') }}
-- The public catalog reflects the run the build checked: its newest last_seen is that run (as_of_run).
-- latest_run_is_fresh checks the run is recent; this checks the served table caught up with it. Older means the
-- run listed no public coffee (its fetches failed, or never landed); newer means the lake holds a later run than the
-- one the build names (`build --run-date` an older run), so the release would claim the wrong run. An empty table
-- has no run to compare and is skipped: an emptied catalog is the volume checks' to catch (catalog_volume_vs_last_build).
{% if var('as_of_run') %}
{{ covenant_skips_if('not exists (from ' ~ ref('public_coffee') ~ ')', 'the catalog is empty, which the volume check judges') }}
select max(last_seen) as newest_last_seen, cast('{{ var("as_of_run") }}' as date) as release_run
from {{ ref('public_coffee') }}
having count(*) > 0 and max(last_seen) is distinct from cast('{{ var("as_of_run") }}' as date)
{% else %}
{{ covenant_not_evaluated('no run was named to check (as_of_run)') }}
{% endif %}
