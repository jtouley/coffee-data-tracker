"""Build small synthetic lakes for tests: a few roasters, a few weekly runs, chosen failures."""

import functools
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml
from covenant.build import earlier
from covenant.build.adopt import adopt
from covenant.contracts import load_tables
from covenant.project import Project

from coffeedata import build, quality
from coffeedata.lake import Lake

# Tests that build with dbt skip where it isn't installed, except under REQUIRE_DBT=1 (CI's test and smoke jobs):
# there a missing dbt fails them, "REQUIRE_DBT is set, but dbt isn't installed" (smoke.require, via conftest's
# dbt_installed fixture), so CI never passes green having built nothing.
needs_dbt = pytest.mark.usefixtures("dbt_installed")

INTERNAL_CONTRACTS = Path(__file__).parent.parent / "contracts" / "internal"

_n = [0]


def for_models(*selectors: str):
    """Declare a model-only test's entire dbt scope once, for collection and build(select=dbt_select)."""
    return pytest.mark.parametrize("dbt_select", [pytest.param(selectors, id=pytest.HIDDEN_PARAM)])


def assert_guards_passed(target: Path, guards: set[str]) -> None:
    """Check every selected test by name. A successful dbt call can match fewer tests than requested."""
    results = json.loads((target / "run_results.json").read_text())["results"]
    actual = [
        (row["unique_id"].split(".")[2], row["status"])
        for row in results
        if row["unique_id"].startswith("test.")
    ]
    assert sorted(actual) == sorted((name, "pass") for name in guards)


def batch() -> str:
    _n[0] += 1
    return f"t{_n[0]:04d}"


def at(d: str, hour: int = 12) -> datetime:
    return datetime.fromisoformat(d).replace(hour=hour, tzinfo=UTC)


def product(
    pid: str, price: float | None = 20.0, available: bool = True, coffee: bool = True, title: str = ""
) -> dict:
    return {
        "product_id": pid,
        "handle": f"h{pid}",
        "url": f"https://x/{pid}",
        # The build classifies from the title, so the default title has to read as coffee (or not).
        "title": title or (f"Coffee {pid} Roast" if coffee else f"Mug {pid}"),
        "platform": "shopify",
        "tags": [],
        "body_hash": f"b{pid}",
        "is_coffee": coffee,
        "variants": [
            {
                "variant_id": f"{pid}-v",
                "title": "12 oz",
                "price_usd": price,
                "grams": 340,
                "available": available,
            }
        ],
    }


def run(
    lake: Lake,
    run_date: str,
    roaster: str,
    products: list[dict] | None,
    hour: int = 12,
    adapter: str = "shopify",
    status: str | None = None,
    partial: bool | None = None,
    coffees: int | None = -1,
    error: str | None = None,
    blocks: list[dict] | None = None,
) -> str:
    """Record one fetch attempt: products=None means the fetch failed (status: e.g. "unavailable" instead of
    "error"); partial: an ok fetch that read only part of the catalog. coffees: the count the crawl recorded
    (default: the products' is_coffee; None: none recorded, as an ELT crawl writes). error: the fetch's error (a
    failure's default is "boom"; on a partial ok fetch, its reason); blocks: the refused responses it recorded."""
    b = batch()
    fetched = at(run_date, hour)
    lake.write_partition(
        "fetches",
        run_date,
        b,
        [
            {
                "run_date": date.fromisoformat(run_date),
                "batch_id": b,
                "fetched_at": fetched,
                "roaster_id": roaster,
                "adapter": adapter,
                "status": status or ("error" if products is None else "ok"),
                "partial": partial,
                "error": error or ("boom" if products is None else None),
                "blocks": blocks,
                "products": len(products or []),
                "coffees": sum(p["is_coffee"] for p in products or []) if coffees == -1 else coffees,
            }
        ],
    )
    if products:
        lake.write_partition(
            "snapshots",
            run_date,
            b,
            [
                p
                | {
                    "run_date": date.fromisoformat(run_date),
                    "batch_id": b,
                    "fetched_at": fetched,
                    "roaster_id": roaster,
                }
                for p in products
            ],
        )
    return b


def probe(
    lake: Lake,
    run_date: str,
    roaster: str,
    status: str = "ok",
    platform: str = "shopify",
    final_host: str | None = None,
) -> None:
    b = batch()
    lake.write_partition(
        "probes",
        run_date,
        b,
        [
            {
                "run_date": date.fromisoformat(run_date),
                "batch_id": b,
                "probed_at": at(run_date, 6),
                "roaster_id": roaster,
                "status": status,
                "final_host": (final_host or roaster) if status == "ok" else "",
                "platform": platform if status == "ok" else "",
            }
        ],
    )


# The shots schema before the app's columns, as files written by older versions have it.
OLD_SHOT_COLUMNS = [
    "shot_id",
    "logged_at",
    "deleted",
    "brewed_at",
    "coffee_id",
    "coffee_freetext",
    "roast_date",
    "grinder_setting",
    "dose_g",
    "yield_g",
    "time_s",
    "water_temp_c",
    "brew_method",
    "rating",
    "taste",
    "is_milk_drink",
    "notes",
]


def old_shot(lake: Lake, shot_id: str, brewed: str, **fields) -> None:
    """Write a shot file exactly as the pre-app code did: v1 columns only, v1 schema file beside it."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from coffeedata.lake import SCHEMAS

    schema = pa.schema([SCHEMAS["shots"].field(c) for c in OLD_SHOT_COLUMNS])
    v1 = lake.root / "shots/shot_id=schema.parquet"
    if not v1.exists():
        pq.write_table(schema.empty_table(), v1)
    row = {
        "shot_id": shot_id,
        "logged_at": at(brewed),
        "deleted": False,
        "brewed_at": at(brewed, 7),
        "grinder_setting": 12.0,
        "dose_g": 18.0,
        "yield_g": 36.0,
        "time_s": 28.0,
        "brew_method": "espresso",
        "rating": 3,
        "is_milk_drink": False,
    } | fields
    pq.write_table(
        pa.Table.from_pylist([{c: row.get(c) for c in OLD_SHOT_COLUMNS}], schema=schema),
        lake.root / f"shots/{shot_id}__{brewed.replace('-', '')}T120000.parquet",
    )


def old_file(root, table: str, rel: str, missing: list[str], *rows: dict) -> None:
    """Write a file under the lake `root` as older code did: without the columns in `missing`, which it didn't
    know about yet. Its rows still have every other column the contract requires (check_required)."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from coffeedata.lake import SCHEMAS

    check_required(table, [dict.fromkeys(missing, "not yet a column") | r for r in rows])
    schema = pa.schema([f for f in SCHEMAS[table] if f.name not in missing])
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    table_ = pa.Table.from_pylist([{f.name: r.get(f.name) for f in schema} for r in rows], schema=schema)
    pq.write_table(table_, path)


# The environment a fixture build ran in: fixed, so fixture rows are the same on every machine and CI run.
FIXTURE_ENV = {"git_sha": "fixture", "ci_run_id": None, "ci_run_url": None, "dbt_version": "fixture",
               "package_versions": "{}"}  # fmt: skip


def build_rows(build_id: str, run_date: str, *rows: dict, **base) -> list[dict]:
    """`builds` rows as quality.record_build writes them: each row (its kind, unique_id and own fields) on the build's
    base columns (quality.build_base), in FIXTURE_ENV; `base` replaces any of those. built_at defaults to the run
    date's midnight (UTC), never later than a real build of that week, so a row added to an existing build (a
    snapshot) never makes it the newest."""
    from coffeedata import quality

    midnight = datetime.fromisoformat(run_date).replace(tzinfo=UTC)
    common = quality.build_base(build_id, run_date, midnight, FIXTURE_ENV) | base
    return [common | r for r in rows]


# The real seed list has ~2,700 roasters that a small lake never fetches; completeness has its own tests.
ANY_SHARE = {"min_attempted_share": 0, "min_ok_share": 0, "min_adapter_ok_share": 0}


def serve_held(lake: Lake, reason: str) -> str:
    """The build just made took more from customers than a release may by itself, so it is held: serve it by its id, as
    the owner does (docs/ingestion/RUNBOOK.md). Its id."""
    before, (held, _, passed) = quality.served(lake), quality.builds(lake)[-1]
    assert passed and before["build_id"] != held
    build.rollback(lake, held, reason, rules_only=True)
    build.push(lake)  # writes the lake's own files of it, which quality reads
    assert quality.served(lake)["build_id"] == held
    return held


def served_now(folder: Path, tables: dict[str, Path], *, built_at: datetime) -> Path:
    """What dbt reads of the release customers get now (COVENANT_SERVED), written as a build writes it: `tables` are
    that release's public tables, a file each."""
    found = Project.load(quality.ROOT)
    contracts, builds = load_tables(found), folder / "covenant"
    adopt(found, f"{built_at:%Y%m%dT%H%M%S}-5e12ed", built_at=built_at, tables={f"main.{t}": p for t, p in tables.items()}, in_use=True,
          reason="a test's release", lake=builds)  # fmt: skip
    laid = folder / "served-now"
    earlier.lay(contracts, builds, earlier.pin(contracts, builds, {}), laid, "1GB")
    return laid


def builds_with(monkeypatch, **over) -> list[dict]:
    """Have every `coffeedata build` of this test give dbt `over` over its own variables. Returns the variables of
    each build so far, as given."""
    from coffeedata import build

    real, seen = build.variables, []

    def variables(lake, extra=None):
        seen.append(real(lake, dict(extra or {}) | over))
        return seen[-1]

    monkeypatch.setattr(build, "variables", variables)
    return seen


def contract(name: str) -> dict:
    """An internal contract (contracts/internal/<name>.odcs.yaml), parsed."""
    return yaml.safe_load((INTERNAL_CONTRACTS / f"{name}.odcs.yaml").read_text())


def contracted(name: str, table: str) -> dict[str, dict]:
    """The columns of one table of an internal contract, by name and in its order."""
    (found,) = [t for t in contract(name)["schema"] if t["name"] == table]
    return {c["name"]: c for c in found["properties"]}


def contracted_values(name: str, table: str, column: str) -> list[str]:
    """The values a contract allows in a column (its enum)."""
    return [e["value"] for e in contracted(name, table)[column]["enum"]]


@functools.cache
def _required() -> dict[str, frozenset[str]]:
    return {
        t["name"]: frozenset(c["name"] for c in t["properties"] if c.get("required"))
        for f in INTERNAL_CONTRACTS.glob("*.odcs.yaml")
        for t in contract(f.name.partition(".")[0])["schema"]
    }


def required_columns(table: str) -> frozenset[str]:
    """The columns a lake table's contract marks required; none for a table without a contract."""
    return _required().get(table, frozenset())


class MissingRequired(AssertionError):
    """A lake row without a column its table's contract requires: a row no writer would write."""


def check_required(table: str, rows: list[dict]) -> None:
    """Raise MissingRequired for the first row that leaves a required column unset (missing or None)."""
    required = required_columns(table)
    for i, r in enumerate(rows):
        if missing := sorted(c for c in required if r.get(c) is None):
            raise MissingRequired(
                f"{table} row {i} has no {', '.join(missing)}, which its contract requires: build the row the "
                f"writer's way (for builds, lakehelp.build_rows)"
            )


def manifest(lake: Lake, run_date: str, roasters: list[str], mode: str = "full") -> None:
    """Record that an ingest of `run_date` set out to fetch `roasters` (what ingest.run writes first)."""
    b = batch()
    lake.write_partition("run_manifests", run_date, b, [
        {"run_date": date.fromisoformat(run_date), "manifest_id": b, "started_at": at(run_date, 6),
         "roaster_id": r, "status": "active", "adapter": "shopify", "mode": mode} for r in roasters])  # fmt: skip


def importer_offers(lake: Lake, tmp, unit_tests: bool = False) -> list[dict]:
    """Build the private importers dbt project (dbt_importers/) over an importers lake, with `tmp` as the checkout
    (importers.ROOT, so into tmp/build/importers.duckdb, its one place), and read its importer_offers, ordered by
    week, importer and row."""
    import contextlib
    from unittest import mock

    import duckdb

    from coffeedata import importers

    with contextlib.chdir(tmp), mock.patch.object(importers, "ROOT", Path(tmp).resolve()):
        assert importers.build(lake, target=Path("importers-target"), unit_tests=unit_tests)
        db = Path(importers.DB).resolve()
    with duckdb.connect(str(db), read_only=True) as con:
        rel = con.sql('select * from importer_offers order by week, importer, "row"')
        return [dict(zip(rel.columns, r, strict=True)) for r in rel.fetchall()]
