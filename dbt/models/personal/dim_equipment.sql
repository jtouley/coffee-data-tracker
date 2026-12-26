-- Current equipment: grinders, machines and baskets, with retired ones kept for history.
select
    equipment_id, user_id, kind, name, model, scale_min, scale_max, scale_step, finer_is_lower, basket_dose_g,
    is_default, retired, notes, updated_at
from {{ ref('stg_equipment') }}
