-- The products of every ok fetch whose crawl recorded no coffee count (stg_fetches.coffees is null: an ELT crawl
-- loads without classifying), one row per (fetch, product), with what the crawl's coffee rule reads (tags decoded,
-- as in int_snapshots).
-- int_fetch_coffees counts them. Fetches from before ELT keep the count their crawl recorded, so they aren't here.
-- The row is picked first and its tags are decoded after: a window keeps every column it is given for every row, and
-- int_tag_map's one value holds thousands of tags.
with picked as (
    select
        s.roaster_id, s.batch_id, s.product_id, {{ product_input_hash('s') }} as input_hash, s.title, s.product_type,
        s.tags, s.body_hash, list_transform(s.variants, lambda v: v.grams) as grams
    from {{ ref('base_snapshots') }} as s
    inner join {{ ref('stg_fetches') }} as f
        on f.roaster_id = s.roaster_id and f.batch_id = s.batch_id and f.status = 'ok' and f.coffees is null
    -- a batch holds one row per product; the order only makes a repeat (none in the lake so far) pick the same row
    qualify row_number() over (
            partition by s.roaster_id, s.batch_id, s.product_id order by s.fetched_at desc, input_hash asc
        ) = 1
)

select
    p.roaster_id, p.batch_id, p.product_id, p.input_hash, p.title, p.product_type,
    {{ decode_tags_with('p.tags', 'm.tag_map') }} as tags, p.body_hash, p.grams
from picked as p
cross join {{ ref('int_tag_map') }} as m
