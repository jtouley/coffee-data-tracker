-- The distinct product versions (input_hash) of int_fetch_product_inputs, with what the crawl's coffee rule reads:
-- each is classified once, however many fetches list it (int_crawl_rule_coffees).
select distinct on (input_hash) input_hash, title, product_type, tags, grams, body_hash, body_text
from {{ ref('int_fetch_product_inputs') }}
