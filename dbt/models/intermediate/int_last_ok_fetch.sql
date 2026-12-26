-- One row per roaster a fetch ever read: its newest ok one, with its coffee count (int_fetches). Two in the same
-- second: the later batch id.
select roaster_id, run_date, batch_id, fetched_at, products, coffees
from {{ ref('int_fetches') }}
where status = 'ok'
qualify row_number() over (partition by roaster_id order by fetched_at desc, batch_id desc) = 1
