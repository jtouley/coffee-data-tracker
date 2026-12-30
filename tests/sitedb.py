"""A hand-made release database holding only the tables site.build reads, so the generated pages can be tested
through the real build without dbt. tests/test_dbt.py builds the site from the real models."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

RELEASE = {"release_run_date": "2026-12-14", "release_build_id": "20261215T061700-abc123"}

# dim_coffee's columns that the site reads, with what an ordinary coffee holds.
COFFEE = {
    "coffee_id": ("varchar", None),
    "roaster_id": ("varchar", "r0.example"),
    "roaster_name": ("varchar", None),
    "roaster_state": ("varchar", "MI"),
    "title": ("varchar", None),
    "url": ("varchar", None),
    "origin_country": ("varchar", None),
    "origin_country_display": ("varchar", None),
    "process": ("varchar", None),
    "roast_level": ("varchar", None),
    "tasting_notes": ("varchar[]", []),
    "price_per_100g": ("double", 5.0),
    "min_price_usd": ("double", 18.0),
    "in_stock": ("boolean", True),
    "catalog_status": ("varchar", "available"),
    "first_seen": ("date", "2026-10-26"),
    "is_listed": ("boolean", True),
    "is_wholesale": ("boolean", False),
    "is_blend": ("boolean", False),
    "is_decaf": ("boolean", False),
}


def coffees(n: int, roasters: int = 10, **fields) -> list[dict]:
    """n coffees spread over the first `roasters` roasters of their state."""
    state = fields.get("roaster_state", "MI")
    return [{"roaster_id": f"r{i % roasters}-{state.lower()}.example", **fields} for i in range(n)]


def write(
    path: Path,
    rows: list[dict],
    new: tuple[str, ...] = (),
    release: dict = RELEASE,
    cities: dict | None = None,
) -> Path:
    """The database for `rows` (each a dim_coffee row, defaults filled in). `new`: the coffee ids that arrived."""
    filled = []
    for i, row in enumerate(rows):
        r = {k: default for k, (_, default) in COFFEE.items()} | row
        r["coffee_id"] = r["coffee_id"] or f"{r['roaster_id']}:{i}"
        r["roaster_name"] = r["roaster_name"] or r["roaster_id"].split(".")[0].upper()
        r["title"] = r["title"] or f"Coffee {i}"
        r["url"] = r["url"] or f"https://{r['roaster_id']}/products/{i}"
        r["origin_country_display"] = r["origin_country_display"] or r["origin_country"]
        filled.append(r)
    source = path.with_suffix(".jsonl")
    source.write_text("".join(json.dumps(r) + "\n" for r in filled))
    path.unlink(missing_ok=True)
    con = duckdb.connect(str(path))
    types = ", ".join(f"{k}: '{t}'" for k, (t, _) in COFFEE.items())
    con.execute(f"create table dim_coffee as select * from read_json('{source}', columns={{{types}}})")
    con.execute("create table city (roaster_id varchar, city varchar)")
    if cities:
        con.executemany("insert into city values (?, ?)", list(cities.items()))
    stamp = [release.get("release_build_id"), release.get("release_run_date")]
    con.execute(
        """create table public_roaster as
        select roaster_id, any_value(roaster_name) as roaster_name, any_value(c.city) as city,
               ?::varchar as release_build_id, ?::date as release_run_date
        from dim_coffee left join city c using (roaster_id) group by 1""",
        stamp,
    )
    con.execute(
        """create table dim_roaster as select roaster_id, 'active' as status, false as is_chain,
        timestamptz '2026-12-14 12:00+00' as last_fetch from public_roaster"""
    )
    con.execute(
        "create table mart_new_arrivals as select * from dim_coffee where list_contains(?, coffee_id)",
        [list(new)],
    )
    con.execute(
        "create table fct_price_event (coffee_id varchar, roaster_id varchar, event varchar, run_date date)"
    )
    con.close()
    return path
