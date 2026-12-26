-- One row: the run this build is of. run_date: var as_of_run, else the latest run the lake holds anything of (one with a
-- manifest and no fetch yet, killed before its first chunk, is still the latest run). counted_run_date: the same, but
-- without the var the latest run that counts for some roaster (int_runs).
{%- set as_of_run = "cast(nullif('" ~ var('as_of_run') ~ "', '') as date)" %}
select
    coalesce({{ as_of_run }}, max(run_date)) as run_date,
    coalesce({{ as_of_run }}, (select max(run_date) from {{ ref('int_runs') }})) as counted_run_date
from {{ ref('int_stored_runs') }}
