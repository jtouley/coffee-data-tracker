"""Whether the Python readers of the lake, which read raw tags, would decide differently from the build, which reads
decoded tags (decode_html_entities). One row per product version of int_tag_decision_inputs, with what differs (none:
an empty list).

registry.py counts a roaster's coffees with `classify.is_coffee`; enrich.py picks Claude's candidates with
`products.needs_claude` / `products.rules` (which apply `classify.excluded` to a stored verdict); verdict.py keys
verdicts by input_hash, over the raw tags, so they join either way. This runs those decisions over both forms:
coffee or not by the rules, excluded or not, and the rule attributes with no verdict and with a "coffee" verdict (a
"not_coffee" verdict gives no attributes either way). The prompt text sent to Claude differs whenever a tag is
decoded, by design, so it isn't compared.

A build keeps the rows whose input is as it was and reads only the others (int_tag_decisions__pending, which covenant
writes; contracts/models/intermediate.odcs.yaml, `incremental`). int_tag_decoding_parity lists the disagreements.
"""

import pyarrow as pa

from coffeedata import classify, products

SCHEMA = pa.schema(
    [("input_hash", pa.string()), ("differs", pa.list_(pa.string())), ("row_input_hash", pa.string())]
)


def decisions(r: dict, tags) -> dict:
    """The tag-driven outputs the Python readers compute for one version."""
    it = products.item(r["title"], r["product_type"], tags, r["grams"], r["body_hash"], r["body_text"])
    return {
        "is_coffee": classify.is_coffee(it),
        "excluded": classify.excluded(it),
        "rules": products.rules(it, None),
        "rules_with_coffee_verdict": products.rules(it, "coffee"),
    }


def differs(r: dict) -> list[str]:
    raw, decoded = decisions(r, r["raw_tags"]), decisions(r, r["tags"])
    return [k for k in raw if raw[k] != decoded[k]]


def model(dbt, session):
    rows = dbt.ref("int_tag_decisions__pending").to_arrow_table().to_pylist()
    made = [{k: r[k] for k in ("input_hash", "row_input_hash")} | {"differs": differs(r)} for r in rows]
    return pa.Table.from_pylist(made, schema=SCHEMA)
