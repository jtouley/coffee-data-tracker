"""What counts as on sale now, for the Python readers of a release's dim_coffee (the site, the health check, the evals).

dbt decides it once and writes it on every coffee: dim_coffee.is_current, is_retail_current and is_single_origin
(dbt/macros/catalog_rules.sql). A release built before those columns doesn't carry them, and such a release is read
too: the site after a rollback, the health check for the week before. For one of those, the same macros are rendered
over the columns it has, so the rule is still written in one place."""

from __future__ import annotations

from functools import cache
from pathlib import Path

CATALOG_MACROS = Path(__file__).resolve().parents[2] / "dbt" / "macros" / "catalog_rules.sql"
COLUMNS = ("is_current", "is_retail_current", "is_single_origin")
# What a dim_coffee from before a column the rules read says of every coffee it has: the releases before is_wholesale
# held retail coffees only, and those before catalog_status had no archived back catalog.
BEFORE = {
    "is_wholesale": "false",
    "catalog_status": "'available'",
    "is_blend": "false",
    "origin_country": "null::varchar",
}


@cache
def _rules() -> dict[str, str]:
    import jinja2

    env = jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False)
    macros = env.from_string(CATALOG_MACROS.read_text()).module
    return {c: str(getattr(macros, c)()) for c in COLUMNS}


def with_current(relation: str, columns: set[str]) -> str:
    """`relation` (a dim_coffee with `columns`) as a subquery that has COLUMNS: its own, or worked out by dbt's macros
    when the release is from before them. A column the rules read that the release lacks too is only read, not added."""
    if columns.issuperset(COLUMNS):
        return f"(select * from {relation})"
    lacks = [c for c in BEFORE if c not in columns]
    had = "".join(f", {BEFORE[c]} as {c}" for c in lacks)
    rules = ", ".join(f"coalesce({sql}, false) as {c}" for c, sql in _rules().items())
    without = f" exclude ({', '.join(lacks)})" if lacks else ""
    keep = "" if columns.isdisjoint(COLUMNS) else f" exclude ({', '.join(sorted(columns & set(COLUMNS)))})"
    return f"(select *{without}, {rules} from (select *{keep}{had} from {relation}))"
