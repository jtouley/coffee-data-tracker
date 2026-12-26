-- Product versions where the Python readers of the lake, which read raw tags, would decide differently from the build,
-- which reads decoded tags (int_tag_decisions). One row per disagreeing (roaster, product, version). The data test
-- python_readers_agree_on_tags fails the build on any row; `coffeedata build` prints them.
select i.roaster_id, i.product_id, i.input_hash, i.title, i.raw_tags, i.tags, d.differs
from {{ ref('int_escaped_tag_inputs') }} as i
inner join {{ ref('int_tag_decisions') }} as d on d.input_hash = i.input_hash
where len(d.differs) > 0
