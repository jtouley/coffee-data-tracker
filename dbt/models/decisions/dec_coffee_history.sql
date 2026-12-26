-- One row per product that ever counted as coffee (dec_product_versions): its history over the records that did. A
-- record from when it didn't count (a mug under the same id) is not part of it.
select s.coffee_id, min(s.run_date) as first_seen, max(s.run_date) as last_seen, count(*) as weeks_listed
from {{ ref('int_snapshots') }} as s
inner join {{ ref('dec_product_versions') }} as d on d.coffee_id = s.coffee_id and d.input_hash = s.input_hash
where d.is_coffee
group by s.coffee_id
