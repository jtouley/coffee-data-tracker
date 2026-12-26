"""Whether each product version is coffee, and its rule-based attributes, from the current code and stored verdicts.

The snapshots keep every product a store lists, coffee or not, and the bodies keep each description, so this is
a pure function of the raw lake and `coffeedata.classify` / `coffeedata.extract`. Where Claude has a stored
verdict for the version (verdict.py, stg_verdicts) it decides coffee or not; the rules decide the rest, and the
rules' outright exclusions always hold, the owner's keyword filters (stg_prefilter) among them. Every build gives
the same result from the same lake, and a fix to the rules applies to every past week without fetching anything
again.

One row of int_product_rule_inputs gives one row here, and nothing else decides it: so a build keeps the rows whose
input is as it was and reads only the others (int_products__pending, which covenant writes; contracts/models/
intermediate.odcs.yaml, `incremental`). Any change to the package or to this file has every row worked out again.
"""

from functools import cache

import pyarrow as pa

from coffeedata import classify, extract, products

SCHEMA = pa.schema(
    [
        ("input_hash", pa.string()),
        ("is_coffee", pa.bool_()),
        ("classified_by", pa.string()),
        ("verdict_model", pa.string()),
        # Why: verdict:<label>, or the rule that decided (products.decide_why). Only for the owner's view
        # (product_decisions); nothing public reads it.
        ("reason", pa.string()),
        # The owner's keyword filter that excludes the version (keyword:<field>:<phrase>), when one does and none of
        # the code's rules already did; prefilter_new: no filter of the served build excluded it, so this build is
        # the first to (eval_prefilter lists those). prefilter_restored: a filter of the served build excluded it and
        # none of this build's does, so it goes back to Claude and the rules; baseline_prefilter names that filter.
        # unfiltered_is_coffee: the answer without any keyword filter (Claude's verdict, else the rules).
        ("prefilter", pa.string()),
        ("prefilter_new", pa.bool_()),
        ("prefilter_restored", pa.bool_()),
        ("baseline_prefilter", pa.string()),
        ("unfiltered_is_coffee", pa.bool_()),
        ("is_wholesale", pa.bool_()),
        ("clean_title", pa.string()),
        ("origin_country", pa.string()),
        ("origin_region", pa.string()),
        ("producer", pa.string()),
        ("process", pa.string()),
        ("varietals", pa.list_(pa.string())),
        ("elevation_masl_min", pa.int32()),
        ("elevation_masl_max", pa.int32()),
        ("roast_level", pa.string()),
        ("tasting_notes", pa.list_(pa.string())),
        ("is_blend", pa.bool_()),
        ("is_decaf", pa.bool_()),
        # The rules leave the coffee incompletely described (extract.needs_llm), so Claude is asked for it.
        ("needs_llm", pa.bool_()),
        ("row_input_hash", pa.string()),
    ]
)
# The rule attributes: after the decision's columns, up to needs_llm (computed separately in row()).
ATTRS = SCHEMA.names[SCHEMA.names.index("clean_title") + 1 : SCHEMA.names.index("needs_llm")]


def row(r: dict, verdict: tuple[str | None, str | None] = (None, None), filters=(), baseline=()) -> dict:
    # The decisions live in coffeedata.products, shared with the enrichment job and the registry.
    item = products.item(r["title"], r["product_type"], r["tags"], r["grams"], r["body_hash"], r["body_text"])
    label, verdict_model = verdict
    is_coffee, classified_by, reason = products.decide_why(item, label, filters)
    keyword = reason.removeprefix("excluded:") if reason.startswith("excluded:keyword:") else None
    was = classify.keyword_match(item, baseline) if classify.exclusion(item) is None else None
    out = {
        "input_hash": r["input_hash"],
        "is_coffee": is_coffee,
        "classified_by": classified_by,
        "verdict_model": verdict_model if classified_by == "claude" else None,
        "reason": reason,
        "prefilter": keyword,
        "prefilter_new": keyword is not None and was is None,
        "prefilter_restored": keyword is None and was is not None,
        "baseline_prefilter": was.name if was is not None else None,
        "unfiltered_is_coffee": products.decide_why(item, label)[0] if keyword or was else is_coffee,
        "is_wholesale": classify.is_wholesale(item),
        "clean_title": item.title,
    }
    e = extract.rules(item) if out["is_coffee"] else None
    return (
        out
        | {a: getattr(e, a) if e else None for a in ATTRS}
        | {"needs_llm": extract.needs_llm(e) if e else None}
    )


@cache
def parsed(filters: tuple[tuple[str, str], ...]) -> tuple[classify.KeywordFilter, ...]:
    return classify.keyword_filters({"phrase": p, "field": f} for p, f in filters)


def chosen(r: dict, which: str) -> tuple[classify.KeywordFilter, ...]:
    return parsed(tuple((f["phrase"], f["field"]) for f in r["filters"] if f[which]))


def model(dbt, session):
    rows = dbt.ref("int_products__pending").to_arrow_table().to_pylist()
    made = [
        row(r, (r["verdict"], r["verdict_model"]), chosen(r, "applies"), chosen(r, "baseline"))
        | {"row_input_hash": r["row_input_hash"]}
        for r in rows
    ]
    return pa.Table.from_pylist(made, schema=SCHEMA)
