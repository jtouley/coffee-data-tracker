-- The refs below sit inside a var check, so dbt would see them only when the build's vars are set; this line
-- declares them whatever the vars (docs/dbt/CONVENTION.md, section 5). The test itself is unchanged.
-- depends_on: {{ ref('int_runs') }}
-- The catalog must come from a recent weekly run: a stopped job must not keep publishing an old catalog as current.
-- Measured against the day of the build (var today), not the run being checked.
{% if var('today') %}
{{ covenant_judges_if('exists (from ' ~ ref('int_runs') ~ ')', 'no run is on record') }}
select max(run_date) as latest_run
from {{ ref('int_runs') }}
having max(run_date) < cast('{{ var("today") }}' as date) - interval {{ var('max_run_age_days') }} day
{% else %}
{{ covenant_not_evaluated('no day of the build was given (today)') }}
{% endif %}
