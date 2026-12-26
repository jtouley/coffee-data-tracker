-- One row per product and version of it the lake holds (coffee_id, input_hash): what the owner decided about it, and
-- whether it counts as coffee. A decision is the owner's include or exclude for the coffee (coffee_id) or, failing
-- that, for the version (input_hash, which every product with that version shares), from stg_decisions; the coffee's
-- own is the more specific one, so it wins. It overrides the classifier (int_products.is_coffee); null: the
-- classifier decides.
select
    v.coffee_id, v.input_hash, coalesce(c.action, h.action) as decision,
    case coalesce(c.action, h.action) when 'include' then true when 'exclude' then false else p.is_coffee end
        as is_coffee
from {{ ref('int_snapshots') }} as v
inner join {{ ref('int_products') }} as p on p.input_hash = v.input_hash
left join {{ ref('stg_decisions') }} as c on c.subject_kind = 'coffee_id' and c.subject = v.coffee_id
left join {{ ref('stg_decisions') }} as h on h.subject_kind = 'input_hash' and h.subject = v.input_hash
-- the version's first record stands for it
qualify row_number() over (partition by v.coffee_id, v.input_hash order by v.run_date, v.product_id) = 1
