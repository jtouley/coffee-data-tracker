-- One row per product (coffee_id): its latest record in int_snapshots, with the run of its first one. Everything that
-- asks what a product is now, or since when it is known, reads this: the catalog, the bag weights, the flags, the
-- owner's list of products and the release's changes.
select s.*, min(s.run_date) over (partition by s.coffee_id) as first_record
from {{ ref('int_snapshots') }} s
qualify row_number() over (partition by s.coffee_id order by s.run_date desc, s.input_hash) = 1
