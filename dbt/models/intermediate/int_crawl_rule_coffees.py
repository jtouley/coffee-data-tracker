"""Whether the crawl's own rule calls each product version coffee: `classify.is_coffee`, the rules alone, as the crawl
counted before ELT (no stored verdict, no listed count). int_fetch_coffees counts them per fetch.

A build keeps the rows whose input is as it was and reads only the others (int_crawl_rule_coffees__pending, which
covenant writes; contracts/models/intermediate.odcs.yaml, `incremental`).
"""

import pyarrow as pa

from coffeedata import classify, products

SCHEMA = pa.schema([("input_hash", pa.string()), ("is_coffee", pa.bool_()), ("row_input_hash", pa.string())])


def model(dbt, session):
    rows = dbt.ref("int_crawl_rule_coffees__pending").to_arrow_table().to_pylist()
    made = []
    for r in rows:
        it = products.item(
            r["title"], r["product_type"], r["tags"], r["grams"], r["body_hash"], r["body_text"]
        )
        made.append(
            {
                "input_hash": r["input_hash"],
                "is_coffee": classify.is_coffee(it),
                "row_input_hash": r["row_input_hash"],
            }
        )
    return pa.Table.from_pylist(made, schema=SCHEMA)
