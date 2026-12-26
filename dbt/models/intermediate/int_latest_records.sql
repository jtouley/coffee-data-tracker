-- One row per product (coffee_id): its latest record in int_snapshots, with the run of its first one. Everything that
-- asks what a product is now, or since when it is known, reads this: the catalog, the bag weights, the flags, the
-- owner's list of products and the release's changes.
select
    coffee_id, run_date, roaster_id, product_id, handle, url, title, platform, vendor, product_type, tags, image,
    body_hash, variants, published_at, fetched_at, input_hash, grams_key,
    min(run_date) over (partition by coffee_id) as first_record
from {{ ref('int_snapshots') }}
qualify row_number() over (partition by coffee_id order by run_date desc, input_hash asc) = 1
