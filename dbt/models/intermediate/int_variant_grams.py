"""Each coffee's latest product version's bag weights, one per variant in the snapshot's order, from the current rules.

The crawler reads a variant's grams from its option's title only, so a weight the store gives in the product title,
in a slug-style option ("1-lb-custom-whole-bean"), in a size tag or in the description is lost, a misread ("1/2 lb"
as 907 g) is kept, and a weight the listing never states (Shopify's variant grams) is trusted.
coffeedata.bag_weight reads the stored text again (pure: the same lake gives the same grams), and a fix to the rules
applies at the next build without fetching anything again. dim_coffee prices bags with these grams.

A build keeps the rows whose input is as it was and reads only the others (int_variant_grams__pending, which covenant
writes; contracts/models/intermediate.odcs.yaml, `incremental`).
"""

import pyarrow as pa

from coffeedata import bag_weight

SCHEMA = pa.schema(
    [
        ("grams_key", pa.string()),
        ("options", pa.int32()),
        ("grams", pa.list_(pa.int32())),
        ("row_input_hash", pa.string()),
    ]
)


def row(r: dict) -> dict:
    options = [(v["title"], v["price"], v["grams"]) for v in r["variants"] or []]
    grams = bag_weight.product_grams(r["title"], r["body_text"], options, tags=r["tags"], handle=r["handle"])
    return {"grams_key": r["grams_key"], "options": len(options), "grams": grams}


def model(dbt, session):
    rows = dbt.ref("int_variant_grams__pending").to_arrow_table().to_pylist()
    made = [row(r) | {"row_input_hash": r["row_input_hash"]} for r in rows]
    return pa.Table.from_pylist(made, schema=SCHEMA)
