"""Each screen's tier by the rules (coffeedata.screen_rules.tier) over its features (int_screen_features), and nothing else.

PROVISIONAL: the rules are not yet scored on a sealed test (eval/roaster_screen/README.md), and nothing shows this tier
to the owner. The evaluation calls the same function with other thresholds, so the rule stays in Python.
"""

import pyarrow as pa

from coffeedata import screen_rules, screen_verdict

SCHEMA = pa.schema(
    [
        ("screen_id", pa.string()),
        ("tier", pa.string()),
        ("reasons", pa.list_(pa.string())),
        ("undecided", pa.bool_()),
        ("rule_version", pa.string()),
    ]
)


def model(dbt, session):
    dbt.config(materialized="table")
    made = []
    for f in dbt.ref("int_screen_features").to_arrow_table().to_pylist():
        tier, reasons = screen_rules.tier(f)
        undecided = screen_verdict.undecided(tier, reasons)
        made.append((f["screen_id"], tier, reasons, undecided, screen_rules.RULE_VERSION))
    return pa.Table.from_pylist([dict(zip(SCHEMA.names, m, strict=True)) for m in made], schema=SCHEMA)
