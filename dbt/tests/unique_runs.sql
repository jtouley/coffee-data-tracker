select roaster_id, run_date, count(*) from {{ ref('int_runs') }} group by all having count(*) > 1
