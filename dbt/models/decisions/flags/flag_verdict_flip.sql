-- Rule verdict_flip (family classifier; coffeedata.rules): the classifier's answer differs from the served
-- release's. removed: public there, not coffee now. added: seen by the served release's run but not public there,
-- coffee now. A product the owner decided is the owner's, not the classifier's: no flag. Nothing served: no flags.
-- One row per flag (the flag_* contract): coffee_id, roaster_id, direction, evidence, evidence_key.
select
    c.coffee_id, c.roaster_id,
    case
        when c.was_public and not c.is_coffee then 'removed'
        when not c.was_public and c.is_coffee and c.first_record <= r.run_date then 'added'
    end as direction,
    to_json({ 'verdict': c.verdict_label, 'classified_by': c.classified_by, 'reason': c.reason }) as evidence,
    direction || ':' || coalesce('verdict:' || c.verdict_label, c.reason) as evidence_key
from {{ ref('dec_catalog_candidates') }} as c
inner join {{ ref('dec_previous_release') }} as r on r.has_coffees and r.run_date is not null
where c.decision is null and direction is not null
