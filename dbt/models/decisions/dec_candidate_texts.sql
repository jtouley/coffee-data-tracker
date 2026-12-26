-- One row per product of the catalog (dec_catalog_candidates) and text of its description that rule shared_body compares:
-- the whole of it and each paragraph, lowercased with its spaces collapsed, of at least min_chars characters.
-- text_hash stands for the text; excerpt is what a flag shows of it.
select
    c.coffee_id, c.roaster_id, c.relevant, md5(t.body_text) as text_hash, left(t.body_text, 300) as excerpt
from {{ ref('dec_catalog_candidates') }} as c
inner join {{ ref('int_product_inputs') }} as i on i.input_hash = c.input_hash
cross join
    unnest(list_distinct(list_transform(
        list_append(string_split(i.body_text, chr(10)), i.body_text),
        lambda x: lower(regexp_replace(trim(x), '\s+', ' ', 'g'))
    ))) as t (body_text)
where length(t.body_text) >= {{ var('rules')['rules']['shared_body']['params']['min_chars'] }}
