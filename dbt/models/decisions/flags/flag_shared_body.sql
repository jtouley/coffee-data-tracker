-- Rule shared_body (family catalog; coffeedata.rules): the description, or a paragraph of it of at least min_chars
-- characters (lowercased, spaces collapsed), is on min_products or more of the roaster's products (their latest
-- records, coffee or not): pasted text, such as a sample pack's paragraph on each coffee it holds. The flag names
-- the most shared such text; evidence_key is its hash, so the products sharing it group together.
select
    t.coffee_id, t.roaster_id, '' as direction,
    to_json({ 'products': s.products, 'text': s.excerpt }) as evidence, t.text_hash as evidence_key
from {{ ref('dec_candidate_texts') }} as t
inner join {{ ref('dec_shared_texts') }} as s on s.roaster_id = t.roaster_id and s.text_hash = t.text_hash
where t.relevant
qualify row_number() over (partition by t.coffee_id order by s.products desc, t.text_hash asc) = 1
