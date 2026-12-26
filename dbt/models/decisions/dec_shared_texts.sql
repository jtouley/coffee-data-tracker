-- One row per roaster and description text that min_products or more of its products carry, coffee or not (rule
-- shared_body): pasted text.
select roaster_id, text_hash, min(excerpt) as excerpt, count(*) as products
from {{ ref('dec_candidate_texts') }}
group by roaster_id, text_hash
having products >= {{ var('rules')['rules']['shared_body']['params']['min_products'] }}
