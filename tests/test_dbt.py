"""Build the dbt project over a synthetic lake and check the derived history (the same SQL the weekly run uses)."""

import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pytest

from coffeedata import registry

from .lakehelp import assert_guards_passed, at, for_models, needs_dbt, probe, product, run

ROOT = Path(__file__).parent.parent
FIX = Path(__file__).parent / "fixtures"
# Every model of the private importers project, which only its own database file may hold.
PRIVATE_MODELS = {p.stem for p in (ROOT / "dbt_importers/models").rglob("*") if p.suffix in (".sql", ".py")}
pytestmark = needs_dbt
_IN_PROCESS_COMMANDS = frozenset({"build", "run", "test"})
_PARSED_MANIFEST = None


@contextmanager
def _temp_env(overrides: dict[str, str]):
    old = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _invoke_dbt(args: list[str], env: dict[str, str], manifest=None):
    """Run dbt in-process via dbtRunner, capturing log lines and closing DuckDB connections on exit."""
    from dbt.adapters.duckdb.connections import DuckDBConnectionManager
    from dbt.cli.main import dbtRunner

    lines: list[str] = []

    def _capture(event) -> None:
        msg = getattr(event.info, "msg", "")
        if msg:
            lines.append(msg)

    buf_out, buf_err = io.StringIO(), io.StringIO()
    old_cwd = os.getcwd()
    with _temp_env(env):
        os.chdir(ROOT)
        try:
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                res = dbtRunner(manifest=manifest, callbacks=[_capture]).invoke(args)
        finally:
            os.chdir(old_cwd)
            DuckDBConnectionManager.close_all_connections()
    return res, "\n".join(lines), buf_out.getvalue(), buf_err.getvalue()


def _cached_manifest():
    """Parse dbt/ once per pytest worker with catalog name `coffee` (matching tmp_path / 'coffee.duckdb')."""
    global _PARSED_MANIFEST
    if _PARSED_MANIFEST is not None:
        return _PARSED_MANIFEST
    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        env = {
            "COVENANT_PROJECT": str(ROOT),
            "COVENANT_STAGED": str(tp / "lake"),
            "COVENANT_WAREHOUSE": str(tp / "coffee.duckdb"),
            "COVENANT_BUILD_ID": "",
            "COVENANT_SERVED": "",
            "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        }
        args = [
            "parse",
            "--no-use-colors",
            "--project-dir",
            "dbt",
            "--profiles-dir",
            "dbt",
            "--vars",
            json.dumps({"config_dir": str(FIX)}),
            "--target-path",
            str(tp / "target"),
            "--log-path",
            str(tp / "logs"),
        ]
        res, log, out, err = _invoke_dbt(args, env)
        if not res.success or res.result is None:
            raise RuntimeError(f"dbt parse failed: {res.exception}\n{log}\n{out}\n{err}")
        _PARSED_MANIFEST = res.result
    return _PARSED_MANIFEST


def run_dbt(lake, tmp_path, *args, build_id="", served="", **extra_vars):
    """dbt over a lake as covenant runs it: the lake's folders are its files, and the build's id is in the
    environment, with the folder of what is served now (lakehelp.served_now), if anything is."""
    cli_args = [
        *args,
        "--no-use-colors",
        "--project-dir",
        "dbt",
        "--profiles-dir",
        "dbt",
        "--vars",
        json.dumps({"config_dir": str(FIX)} | extra_vars),
        "--target-path",
        str(tmp_path / "target"),
        "--log-path",
        str(tmp_path / "logs"),
    ]
    env = {
        "COVENANT_PROJECT": str(ROOT),
        "COVENANT_STAGED": str(lake.root),
        "COVENANT_WAREHOUSE": str(tmp_path / "coffee.duckdb"),
        "COVENANT_BUILD_ID": build_id,
        "COVENANT_SERVED": str(served),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    if not args or args[0] not in _IN_PROCESS_COMMANDS:
        return subprocess.run(
            ["dbt", *cli_args], cwd=ROOT, env=os.environ | env, capture_output=True, text=True
        )
    res, log, out, err = _invoke_dbt(cli_args, env, manifest=copy.deepcopy(_cached_manifest()))
    # What the console would have shown, once: dbt prints each event and also hands it to the callback.
    stdout = out or log
    stderr = err if not res.exception else f"{err}\n{res.exception}".strip()
    return subprocess.CompletedProcess(["dbt", *cli_args], 0 if res.success else 1, stdout, stderr)


def build(
    lake, tmp_path, check=True, *, select: str | Sequence[str] | None = None, tests: bool = True, **extra_vars
):
    db = tmp_path / "coffee.duckdb"
    if db.exists():
        db.unlink()
    sel = [select] if isinstance(select, str) else list(select or ())
    # Like the weekly build, without dbt's unit tests: test_dbt_unit_tests runs those.
    # Always use `build` (never `run`) so seed dependencies (usps_states, iso_3166_1, ...) load too.
    cmd = (
        ["build", "--exclude", "resource_type:unit_test"]
        if tests
        else [
            "build",
            "--exclude",
            "resource_type:test",
            "resource_type:unit_test",
        ]
    )
    if sel:
        cmd.extend(["--select", *sel])
        if tests:
            cmd.extend(["--indirect-selection", "empty"])
    r = run_dbt(lake, tmp_path, *cmd, **extra_vars)
    if not check:
        return r
    assert r.returncode == 0, r.stdout[-4000:]
    con = duckdb.connect(str(db), read_only=True)
    # The main build's database (what the release, the site, the exports and the MCP server read) never holds a table
    # of the private importers project (dbt_importers/).
    built = {t for (t,) in con.execute("select table_name from information_schema.tables").fetchall()}
    assert not built & PRIVATE_MODELS, built & PRIVATE_MODELS
    assert not any("importer" in t or "royal" in t for t in built), built
    return con


@for_models("+dim_coffee", "+fct_price_event")
def test_price_events_only_for_coffees_in_dim_coffee(lake, tmp_path, dbt_select):
    """dim_coffee keeps a product only if its latest version is coffee; fct_price_event filtered each version on its
    own, so a product reclassified as not coffee kept its events and read as `removed` (2026-11-16: 1,313 events
    for coffees the catalog didn't have, the relationships warning up from 70)."""
    rid = "onyxcoffeelab.com"
    run(lake, "2026-10-19", rid, [product("A", 20.0), product("R", 15.0, title="Ethiopia Guji Natural")])
    # R's next version reads as not coffee (a verdict or the rules): dim_coffee drops it, with its history.
    run(lake, "2026-10-26", rid, [product("A", 21.0), product("R", 15.0, coffee=False, title="Guji Mug")])
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    assert {r[0] for r in con.execute("select product_id from dim_coffee").fetchall()} == {"A"}
    events = sorted(con.execute("select run_date, coffee_id, event from fct_price_event").fetchall())
    assert events == [
        (date(2026, 10, 19), f"{rid}:A", "new"),
        (date(2026, 10, 26), f"{rid}:A", "price"),
    ]  # no `new` and no false `removed` for R
    assert con.execute(
        "select count(*) from fct_price_event where coffee_id not in (select coffee_id from dim_coffee)"
    ).fetchone() == (0,)


def test_history_is_derived_from_successful_runs(lake, tmp_path):
    rid = "onyxcoffeelab.com"
    run(
        lake,
        "2026-10-19",
        rid,
        [product("A", 20.0), product("B", 18.0), product("M", coffee=False, title="Mug")],
    )
    run(lake, "2026-10-26", rid, None)  # failed fetch: must not look like a delisting
    run(lake, "2026-11-02", rid, [product("A", 22.0), product("C", 25.0)])
    sel = ("+fct_price_event", "+dim_coffee", "+dim_roaster", "+mart_new_arrivals")
    con = build(lake, tmp_path, select=sel, tests=False)

    events = sorted(
        con.execute(
            "select run_date, coffee_id, event, price_usd, previous_price_usd from fct_price_event"
        ).fetchall()
    )
    d1, d3 = date(2026, 10, 19), date(2026, 11, 2)
    assert events == [
        (d1, f"{rid}:A", "new", 20.0, None),
        (d1, f"{rid}:B", "new", 18.0, None),
        (d3, f"{rid}:A", "price", 22.0, 20.0),
        (d3, f"{rid}:B", "removed", None, 18.0),
        (d3, f"{rid}:C", "new", 25.0, None),
    ]
    coffees = {
        r[0]: r[1:]
        for r in con.execute(
            "select product_id, is_listed, in_stock, first_seen, last_seen from dim_coffee"
        ).fetchall()
    }
    assert coffees["B"] == (False, False, d1, d1)  # delisted but kept: history still resolves (finding 6)
    assert coffees["A"][:2] == (True, True) and "M" not in coffees
    assert con.execute("select status from dim_roaster where roaster_id = ?", [rid]).fetchone()[0] == "active"
    assert con.execute("select count(*) from mart_new_arrivals").fetchone()[0] == 1  # C
    con.close()

    # Re-running a week (another successful batch the same day) changes nothing downstream.
    run(lake, "2026-11-02", rid, [product("A", 22.0), product("C", 25.0)], hour=18)
    con2 = build(lake, tmp_path, select="+fct_price_event", tests=False)
    assert (
        sorted(
            con2.execute(
                "select run_date, coffee_id, event, price_usd, previous_price_usd from fct_price_event"
            ).fetchall()
        )
        == events
    )


def test_new_snapshot_column_keeps_raw_immutable_and_builds_idempotent(lake, tmp_path, monkeypatch):
    import hashlib

    from coffeedata import lake as lake_mod

    rid = "onyxcoffeelab.com"
    # Week 1 written before snapshots had published_at; week 2 after.
    old = lake_mod.SCHEMAS["snapshots"]
    monkeypatch.setitem(lake_mod.SCHEMAS, "snapshots", old.remove(old.get_field_index("published_at")))
    run(lake, "2026-10-19", rid, [product("A"), product("B", available=False) | {"tags": ["Archived"]}])
    monkeypatch.setitem(lake_mod.SCHEMAS, "snapshots", old)
    pub = datetime(2024, 3, 1, 14, 30, tzinfo=UTC)
    run(lake, "2026-10-26", rid, [product("A") | {"published_at": pub}, product("C") | {"published_at": pub}])

    def raw() -> dict[str, str]:  # every data file in the lake, by content (schema files are zero-row)
        return {str(p.relative_to(lake.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in lake.root.rglob("*.parquet") if "schema" not in p.name}  # fmt: skip

    def marts(con, observed: bool = True) -> dict[str, list]:
        cols = {m: "*" for m in ("dim_coffee", "public_coffee")}
        cols["fct_price_event"] = "*" if observed else "* exclude (fetched_at)"
        return {m: con.execute(f"select {c} from {m} order by all").fetchall() for m, c in cols.items()}

    sel = ("+dim_coffee", "+public_coffee", "+fct_price_event")
    before = raw()
    con = build(lake, tmp_path, select=sel, tests=False)
    first, first_unobserved = marts(con), marts(con, observed=False)
    con.close()
    lake_mod.Lake()  # refreshes the local schema file only
    second = marts(build(lake, tmp_path, select=sel, tests=False))
    assert raw() == before and first == second  # raw untouched; same lake, same tables

    got = {r[0]: r[1:] for r in build(lake, tmp_path, select="+dim_coffee", tests=False).execute(
        "select product_id, catalog_status, published_at from dim_coffee").fetchall()}  # fmt: skip
    assert got == {"A": ("available", pub), "B": ("delisted", None), "C": ("available", pub)}

    # Re-running the week adds a batch (never rewrites one) and changes nothing downstream.
    run(
        lake,
        "2026-10-26",
        rid,
        [product("A") | {"published_at": pub}, product("C") | {"published_at": pub}],
        hour=18,
    )
    assert set(before) < set(raw()) and all(raw()[k] == v for k, v in before.items())
    # The latest successful batch of a week wins (a forced re-fetch replaces bad data), so only the time its
    # events were observed moves; every coffee, status, price and event is the same.
    assert marts(build(lake, tmp_path, select=sel, tests=False), observed=False) == first_unobserved


@for_models("+dim_coffee", "+dim_roaster")
def test_catalog_status_separates_current_from_back_catalog(lake, tmp_path, dbt_select):
    rid = "onyxcoffeelab.com"
    tagged = lambda pid, tags, **kw: product(pid, **kw) | {"tags": tags}  # noqa: E731
    run(lake, "2026-10-19", rid, [product("GONE")])
    run(
        lake,
        "2026-10-26",
        rid,
        [
            product("NOW"),
            product("OUT", available=False),
            tagged("OLD", ["Archived"], available=False),
            tagged("OLD2", ["past-offering"], available=False),
            tagged("SOON", ["preorder-ship-date:2026-11-05"]),
            tagged(
                "BACK", ["archive"]
            ),  # archived, but buyable again: what matters now is that it's in stock
            tagged("PASTA", ["Pasta"], available=False),
            tagged("SLUG", ["past_offering"], available=False),
            tagged("SOON2", ["coming-soon"]),
            tagged("SHIPPED", ["preorder-ship-date:2026-10-01"]),  # ship date before this run: a leftover tag
        ],
    )
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    got = dict(con.execute("select product_id, catalog_status from dim_coffee").fetchall())
    assert got == {
        "GONE": "delisted",
        "NOW": "available",
        "OUT": "sold_out",
        "OLD": "archived",
        "OLD2": "archived",
        "SOON": "preorder",
        "BACK": "available",
        "PASTA": "sold_out",
        "SLUG": "archived",
        "SOON2": "preorder",
        "SHIPPED": "available",
    }
    # Counts describe the current catalog; the archived back catalog is counted on its own.
    listed, archived = con.execute(
        "select coffees_listed, coffees_archived from dim_roaster where roaster_id = ?", [rid]
    ).fetchone()
    assert (listed, archived) == (7, 3)  # 10 listed this run, less OLD, OLD2 and SLUG


@for_models("+mart_new_arrivals")
def test_new_arrivals_are_newly_published_not_newly_fetched(lake, tmp_path, dbt_select):
    rid = "onyxcoffeelab.com"
    run(lake, "2026-10-19", rid, [product("A")])
    old, new = datetime(2024, 3, 1, tzinfo=UTC), datetime(2026, 10, 22, tzinfo=UTC)
    run(lake, "2026-10-26", rid, [
        product("A"),
        product("BACKLIST") | {"published_at": old},  # first fetched now (pagination), published long ago
        product("FRESH") | {"published_at": new},  # published after the previous run
        product("UNKNOWN"),  # no publish time (not Shopify): still counts
    ])  # fmt: skip
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    assert sorted(r[0] for r in con.execute("select coffee_id from mart_new_arrivals").fetchall()) == [
        f"{rid}:FRESH", f"{rid}:UNKNOWN",
    ]  # fmt: skip


@for_models("+fct_price_event")
def test_relisting(lake, tmp_path, dbt_select):
    rid = "onyxcoffeelab.com"
    run(lake, "2026-10-19", rid, [product("A"), product("B")])
    run(lake, "2026-10-26", rid, [product("A")])
    run(lake, "2026-11-02", rid, [product("A"), product("B")])
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    b = con.execute(
        "select run_date, event from fct_price_event where coffee_id like '%:B' order by 1"
    ).fetchall()
    assert b == [
        (date(2026, 10, 19), "new"),
        (date(2026, 10, 26), "removed"),
        (date(2026, 11, 2), "relisted"),
    ]


def test_repeated_variant_ids_in_raw_snapshots(lake, tmp_path):
    # Raw snapshots written before the generic adapter de-duplicated SKUs: same variant_id on every offer.
    p = product("A")
    p["variants"] = [
        p["variants"][0] | {"variant_id": "SKU", "title": t} for t in ("Whole bean", "Drip", "Espresso")
    ]
    run(lake, "2026-10-26", "ikoncoffee.com", [p])
    grain = "unique_key_fct_price_event_coffee_id__variant_id__run_date__event"
    con = build(lake, tmp_path, select=("+fct_price_event", grain))
    assert_guards_passed(tmp_path / "target", {grain})
    assert sorted(con.execute("select variant_id, event from fct_price_event").fetchall()) == [
        ("SKU", "new"),
        ("SKU#1", "new"),
        ("SKU#2", "new"),
    ]


@for_models("+dim_roaster")
def test_python_and_dbt_agree_on_roaster_status(lake, tmp_path, dbt_select):
    a, b, c = "onyxcoffeelab.com", "intelligentsia.com", "vividcoffee.com"
    run(lake, "2026-10-19", a, [product("1")])
    run(lake, "2026-10-19", b, [product("1", coffee=False)])
    for d in ("2026-10-19", "2026-10-26", "2026-11-02"):
        run(lake, d, c, None)
    probe(lake, "2026-11-03", a, status="unreachable")
    probe(lake, "2026-11-04", b, status="http_430", platform="")  # a pause: not counted as probed, in either
    probe(lake, "2026-11-05", b, status="pause_503", platform="")  # a 5xx that asked us to wait: the same
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    dbt_status = dict(con.execute("select roaster_id, status from dim_roaster").fetchall())
    current = registry.current(lake, FIX / "roasters.csv")
    py_status = {s.roaster.roaster_id: s.status for s in current}
    assert dbt_status == py_status
    # the pauses are skipped alike: the last probe is the one before them, in Python and in dbt
    py_probed = {s.roaster.roaster_id: s.last_probed for s in current}
    sql = "select roaster_id, cast(last_probed as varchar) from dec_roaster_state"
    dbt_probed = dict(con.execute(sql).fetchall())
    assert dbt_probed[b] == py_probed[b] and py_probed[b] not in ("2026-11-04", "2026-11-05")
    assert (py_status[a], py_status[b], py_status[c]) == ("active", "no_coffee", "unreachable")


@for_models("+dim_roaster")
def test_python_and_dbt_agree_on_no_catalog_and_platformless_roasters(lake, tmp_path, dbt_select):
    """The status CASE's last branches (dec_roaster_crawl, which the crawl runs too): an ok fetch with no products is
    no_catalog; a probe that answered with an HTTP error (platform http_<code>) or a roaster with no platform at all
    is unreachable, however its fetches went."""
    a, b, c = "onyxcoffeelab.com", "intelligentsia.com", "newroaster.example"
    run(lake, "2026-10-19", a, [])  # ok, nothing listed
    probe(lake, "2026-10-18", b, platform="http_404")
    run(lake, "2026-10-19", b, [product("1")])  # even with an ok fetch of coffee
    lake.write(
        "registry",
        "registry/source=overture/x.parquet",
        [
            {
                "added_at": datetime(2026, 10, 1, tzinfo=UTC),
                "source": "overture",
                "roaster_id": c,
                "name": "New",
            }
        ],
    )  # never probed: no platform
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    dbt_status = dict(con.execute("select roaster_id, status from dim_roaster").fetchall())
    py_status = {s.roaster.roaster_id: s.status for s in registry.current(lake, FIX / "roasters.csv")}
    assert dbt_status == py_status
    assert (py_status[a], py_status[b], py_status[c]) == ("no_catalog", "unreachable", "unreachable")


@for_models("+dim_roaster", "+public_roaster", "+public_coffee", "+public_price_event")
def test_one_store_is_one_roaster_in_python_dbt_and_the_public_tables(lake, tmp_path, dbt_select):
    """eval/roaster_dedup: a second domain whose site resolves to an active roaster's store is an alias, in the
    crawl's state (registry.current) and in dbt alike. Discovery adds intelligentsiacoffee.com, whose probe lands on
    www.Intelligentsia.com (any case): while it is only pending it is already the alias, so it is never crawled, and
    once both were read the id equal to the host stays canonical. The alias is in no public table."""
    from datetime import UTC, datetime

    from coffeedata import ingest

    main, alias = "intelligentsia.com", "intelligentsiacoffee.com"
    lake.write(
        "registry",
        "registry/source=overture/x.parquet",
        [{"added_at": datetime(2026, 11, 1, tzinfo=UTC), "source": "overture", "roaster_id": alias,
          "name": "Intelligentsia Coffee"}],
    )  # fmt: skip
    run(lake, "2026-10-26", main, [product("A", 20.0), product("B", 18.0)])
    probe(lake, "2026-11-01", alias, final_host="www.Intelligentsia.com")
    py = {s.roaster.roaster_id: s.status for s in registry.current(lake, FIX / "roasters.csv")}
    assert (py[main], py[alias]) == ("active", "alias")
    assert alias not in {s.roaster.roaster_id for s in ingest.select_states(lake, "2026-11-02")[0]}
    # Crawled anyway (as before this change), the same products under the second id: still one store.
    run(lake, "2026-11-02", alias, [product("A", 20.0), product("B", 18.0)])
    run(lake, "2026-11-02", main, [product("A", 20.0), product("B", 18.0)])
    con = build(
        lake,
        tmp_path,
        select=dbt_select,
        tests=False,
    )
    dbt = {
        r[0]: r[1:]
        for r in con.execute("select roaster_id, status, canonical_roaster_id from dim_roaster").fetchall()
    }
    py = {
        s.roaster.roaster_id: (s.status, s.canonical_roaster_id)
        for s in registry.current(lake, FIX / "roasters.csv")
    }
    assert dbt == py
    assert dbt[alias] == ("alias", main) and dbt[main] == ("active", main)
    assert [
        r[0]
        for r in con.execute(
            "select roaster_id from public_roaster where roaster_id like 'intell%'"
        ).fetchall()
    ] == [main]
    for t in ("public_coffee", "public_price_event"):
        assert con.execute(f"select count(*) from {t} where roaster_id = ?", [alias]).fetchone() == (0,), t
    assert con.execute("select count(*) from public_coffee where roaster_id = ?", [main]).fetchone() == (2,)


def test_a_store_keeps_its_alias_through_an_outage_a_week_without_coffee_and_an_opt_out(lake, tmp_path):
    """Review of #137 (H1, M7): grouping never reads the crawl status, so the canonical id going unreachable, then
    reading no coffee, then opting out never makes its alias a store of its own again. Each time the build passes
    (public_roasters_unique_by_host and roaster_aliases_resolve are error tests), the alias is never crawled or
    public, and Python's state agrees with dbt's on every roaster's status and canonical id."""
    from datetime import UTC, datetime

    from coffeedata import ingest

    main, alias = "intelligentsia.com", "intelligentsiacoffee.com"

    def registry_row(rid, **kw):
        lake.write(
            "registry",
            f"registry/source=overture/{rid}-{len(kw)}.parquet",
            [{"added_at": datetime(2026, 10, 1, tzinfo=UTC), "source": "overture", "roaster_id": rid, "name": rid}
             | kw],
        )  # fmt: skip

    registry_row(alias)
    run(lake, "2026-10-12", main, [product("A", 20.0)])
    run(lake, "2026-10-12", alias, [product("A", 20.0)])  # both read before the change
    probe(lake, "2026-10-13", alias, final_host="www.intelligentsia.com")

    def check(expected_main_status):
        con = build(
            lake,
            tmp_path,
            select=("+public_roasters_unique_by_host", "+roaster_aliases_resolve", "+dim_coffee"),
        )
        dbt = {r[0]: r[1:] for r in con.execute("select roaster_id, status, canonical_roaster_id from dim_roaster")
               .fetchall()}  # fmt: skip
        py = {s.roaster.roaster_id: (s.status, s.canonical_roaster_id)
              for s in registry.current(lake, FIX / "roasters.csv")}  # fmt: skip
        assert dbt == py
        assert dbt[main] == (expected_main_status, main) and dbt[alias] == ("alias", main)
        assert con.execute(
            "select count(*) from public_roaster where roaster_id = ?", [alias]
        ).fetchone() == (0,)
        assert con.execute("select count(*) from dim_coffee where roaster_id = ?", [alias]).fetchone() == (0,)
        con.close()
        assert alias not in {s.roaster.roaster_id for s in ingest.select_states(lake, "2026-11-30")[0]}

    for d in ("2026-10-19", "2026-10-26", "2026-11-02"):
        run(lake, d, main, None)  # the canonical store is down for 3 runs
    check("unreachable")
    run(lake, "2026-11-09", main, [product("M", coffee=False)])  # back, with only a mug for sale
    check("no_coffee")
    registry_row(main, opted_out=True)  # the store opts out: its other domain stays out too
    check("opted_out")


def test_a_stranded_store_warns_and_two_stores_on_a_parked_host_are_two(lake, tmp_path):
    """Final review of #137. N1: a canonical id that stays unreachable while its alias still answers is a store
    nobody crawls, so stranded_alias_stores warns (the runbook's fix is alias_of). N2: two published stores whose
    domains both lapsed to a parked host (hugedomains.com, seed shared_hosts) are two stores, as the alias rule has
    them, so public_roasters_unique_by_host (error) passes."""
    import re
    from datetime import UTC, datetime

    main, alias = "intelligentsia.com", "intelligentsiacoffee.com"
    lake.write(
        "registry",
        "registry/source=overture/x.parquet",
        [
            {
                "added_at": datetime(2026, 10, 1, tzinfo=UTC),
                "source": "overture",
                "roaster_id": alias,
                "name": alias,
            }
        ],
    )
    run(lake, "2026-10-12", main, [product("A", 20.0)])
    for d in ("2026-10-19", "2026-10-26", "2026-11-02"):
        run(lake, d, main, None)  # gone for good
    probe(lake, "2026-11-03", alias, final_host="www.intelligentsia.com")  # the alias still answers
    for rid in ("counterculturecoffee.com", "anaheimcoffee.com"):
        run(lake, "2026-11-02", rid, [product("B", 18.0)])
        probe(lake, "2026-11-03", rid, final_host="www.hugedomains.com", platform="other")
    r = build(
        lake,
        tmp_path,
        check=False,
        select=("+stranded_alias_stores", "+public_roasters_unique_by_host"),
    )
    assert r.returncode == 0, r.stdout[-3000:]
    assert re.search(r"WARN 1 stranded_alias_stores", r.stdout), r.stdout[-3000:]
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    assert con.execute(
        "select alias_id, canonical_id from main_dbt_test__audit.stranded_alias_stores"
    ).fetchall() == [(alias, main)]
    public = {r[0] for r in con.execute("select roaster_id from public_roaster").fetchall()}
    assert {"counterculturecoffee.com", "anaheimcoffee.com"} <= public
    con.close()


@for_models("+dim_roaster", "+int_fetch_coffees")
def test_roaster_status_reads_the_recorded_coffee_count_else_counts_it(lake, tmp_path, dbt_select):
    """Status is decided as on main, from the last ok fetch's coffee count. A fetch from before ELT keeps the count
    its crawl recorded, even where today's rules see no coffee (kaldi.com 2026-10-26: 3,459 recorded, while its
    first 5,000 products, cut at the page cap, are equipment parts; hikersbrewcoffee.com: 6). A fetch whose crawl
    recorded none (ELT) is counted with the crawl's rule, classify.is_coffee (int_fetch_coffees)."""
    # The fixture registry's roasters, standing in for: kaldi.com, hikersbrewcoffee.com, an ELT fetch with a
    # coffee, and an ELT fetch with only gear.
    KALDI, HIKER, ELT, GEAR = (
        "counterculturecoffee.com",
        "intelligentsia.com",
        "onyxcoffeelab.com",
        "anaheimcoffee.com",
    )
    gear = [product("P1", coffee=False), product("P2", coffee=False)]
    run(lake, "2026-10-26", KALDI, gear, coffees=3459)
    run(lake, "2026-10-28", KALDI, None)  # a later failure doesn't change the last ok fetch
    run(lake, "2026-10-26", HIKER, [product("1"), product("M", coffee=False)], coffees=6)
    run(lake, "2026-11-02", ELT, [product("1"), product("M", coffee=False)], coffees=None)
    run(lake, "2026-11-02", GEAR, gear, coffees=None, adapter="woocommerce")
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    dbt_status = dict(con.execute("select roaster_id, status from dim_roaster").fetchall())
    counted = dict(con.execute("select roaster_id, coffees from int_fetch_coffees").fetchall())
    con.close()
    py_status = {s.roaster.roaster_id: s.status for s in registry.current(lake, FIX / "roasters.csv")}
    want = {
        KALDI: "active",
        HIKER: "active",
        ELT: "active",
        GEAR: "no_coffee",
    }
    assert {k: dbt_status[k] for k in want} == want == {k: py_status[k] for k in want}
    assert counted == {ELT: 1, GEAR: 0}  # only the fetches without a recorded count


def test_public_tables_are_facts_only_and_filtered(lake, tmp_path):
    from datetime import UTC, datetime

    from coffeedata import public

    now = datetime(2026, 10, 1, tzinfo=UTC)
    lake.write(
        "registry",
        "registry/source=osm/x.parquet",
        [{"added_at": now, "source": "osm", "roaster_id": "osmonly.coffee", "name": "OSM Only"}],
    )
    lake.write(
        "registry",
        "registry/source=manual/y.parquet",
        [{"added_at": now, "source": "manual", "roaster_id": "vividcoffee.com", "opted_out": True}],
    )
    for rid in ("onyxcoffeelab.com", "osmonly.coffee", "vividcoffee.com"):
        probe(lake, "2026-10-18", rid)
        run(lake, "2026-10-19", rid, [product("A"), product("M", coffee=False)])
    con = build(lake, tmp_path)

    roasters = {r[0] for r in con.execute("select roaster_id from public_roaster").fetchall()}
    assert "onyxcoffeelab.com" in roasters
    assert "osmonly.coffee" not in roasters and "vividcoffee.com" not in roasters  # ODbL-only, opted out
    assert {r[0] for r in con.execute("select distinct roaster_id from public_coffee").fetchall()} == {
        "onyxcoffeelab.com"
    }
    cols = {
        r[0]
        for r in con.execute(
            "select column_name from information_schema.columns where table_name = 'public_coffee'"
        ).fetchall()
    }
    assert "source_url" in cols and not cols & {"image", "handle", "product_id", "body_hash", "tags"}
    con.close()

    out = public.export(tmp_path / "coffee.duckdb", str(tmp_path / "public"))
    assert out["tables"]["public_coffee"] == 1
    # The licence text travels with the data, as LICENSE, once the repository has it (public.license_file()).
    assert (tmp_path / "public" / "LICENSE").is_file() == (public.license_file() is not None)
    assert sorted(p.name for p in (tmp_path / "public").iterdir() if p.name != "LICENSE") == [
        "manifest.json",
        "public_coffee.parquet",
        "public_market_weekly.parquet",
        "public_price_event.parquet",
        "public_roaster.parquet",
    ]

    # The gate asks it of the finished tables too: a public roaster that has opted out fails the build.
    with duckdb.connect(str(tmp_path / "coffee.duckdb")) as con:
        con.execute("update dim_roaster set opted_out = true where roaster_id = 'onyxcoffeelab.com'")
    rule = "odcs__public_roaster__no_opted_out_roaster_is_public"
    r = run_dbt(lake, tmp_path, "test", "--select", rule)
    assert r.returncode != 0 and "ERROR=1" in r.stdout and rule in r.stdout, r.stdout[-2000:]


def test_public_tables_never_carry_an_openstreetmap_value(lake, tmp_path):
    """Field-level provenance (#90): a roaster known from an open source and later found by OpenStreetMap (ODbL)
    publishes the open source's name, city and state in public_roaster and public_coffee, never OpenStreetMap's.
    A city only OpenStreetMap gave is not published. The gate test public_values_have_open_provenance passes."""
    now = datetime(2026, 10, 1, tzinfo=UTC)
    later = datetime(2026, 10, 8, tzinfo=UTC)
    lake.write("registry", "registry/source=overture-2026-09-17.0/a.parquet", [
        {"added_at": now, "source": "overture-2026-09-17.0", "roaster_id": "overture.coffee",
         "name": "Overture Roasters", "state": "OR", "locations": 1},
    ])  # fmt: skip
    lake.write("registry", "registry/source=osm/b.parquet", [
        {"added_at": later, "source": "osm", "roaster_id": "overture.coffee", "name": "OSM Roasters",
         "city": "Portland", "state": "WA", "locations": 1},
        # curated in the seed (tests/fixtures/roasters.csv: Onyx Coffee Lab, Rogers, AR)
        {"added_at": later, "source": "osm", "roaster_id": "onyxcoffeelab.com", "name": "Onyx OSM",
         "city": "Bentonville", "state": "MO", "locations": 1},
    ])  # fmt: skip
    for rid in ("onyxcoffeelab.com", "overture.coffee"):
        probe(lake, "2026-10-18", rid)
        run(lake, "2026-10-19", rid, [product("A")])
    con = build(lake, tmp_path, select="+public_values_have_open_provenance", tests=False)

    assert con.execute(
        "select roaster_id, roaster_name, city, state from public_roaster order by roaster_id"
    ).fetchall() == [
        ("onyxcoffeelab.com", "Onyx Coffee Lab", "Rogers", "AR"),
        ("overture.coffee", "Overture Roasters", None, "OR"),
    ]
    assert con.execute(
        "select distinct roaster_id, roaster_name, roaster_state from public_coffee order by roaster_id"
    ).fetchall() == [
        ("onyxcoffeelab.com", "Onyx Coffee Lab", "AR"),
        ("overture.coffee", "Overture Roasters", "OR"),
    ]
    con.close()
    r = run_dbt(lake, tmp_path, "test", "--select", "public_values_have_open_provenance")
    assert r.returncode == 0 and "PASS=1 " in r.stdout, r.stdout[-2000:]


@for_models("+fct_shot", "+mart_dial_in", "+dim_equipment", "+mart_bag")
def test_old_and_new_shots_with_equipment_and_bags(lake, tmp_path, dbt_select):
    from datetime import datetime

    from coffeedata.lake import SCHEMAS
    from coffeedata.models import Bag, Equipment, Shot
    from coffeedata.shots import record

    from .lakehelp import at, old_shot

    rid = "onyxcoffeelab.com"
    run(lake, "2026-10-19", rid, [product("A", title="Geometry")])
    old_shot(lake, "old1", "2026-10-20", coffee_id=f"{rid}:A", rating=4)
    old_shot(lake, "old2", "2026-10-21", coffee_freetext="Cafe bag", time_s=22.0)

    def equip(e: Equipment, when: datetime) -> None:
        lake.write(
            "equipment",
            f"equipment/{e.equipment_id}__{when:%Y%m%dT%H%M%S}.parquet",
            [e.model_dump() | {"logged_at": when}],
        )

    g = Equipment(
        equipment_id="g1",
        user_id="u1",
        kind="grinder",
        name="Grinder",
        scale_min=0,
        scale_max=90,
        scale_step=0.5,
    )
    equip(g, at("2026-10-22", 6))
    equip(g.model_copy(update={"name": "DF64 V2"}), at("2026-10-22", 7))  # a correction: latest wins
    bag = Bag(
        bag_id="b1",
        user_id="u1",
        coffee_id=f"{rid}:A",
        coffee_freetext="Onyx Geometry",
        roast_date="2026-10-15",
    )
    lake.write(
        "bags", "bags/b1__20261022T060000.parquet", [bag.model_dump() | {"logged_at": at("2026-10-22", 6)}]
    )
    for i, (grind, rating) in enumerate([(11.0, 3), (10.0, 5)]):
        record(
            Shot(
                shot_id=f"new{i}",
                brewed_at=at("2026-10-23", 7 + i),
                grinder_setting=grind,
                dose_g=18,
                yield_g=36,
                time_s=29,
                rating=rating,
                user_id="u1",
                grinder_id="g1",
                bag_id="b1",
                source="app",
            ),
            lake,
        )
    assert set(SCHEMAS["shots"].names) - {"logged_at", "deleted"} <= set(Shot.model_fields) | {"logged_at"}

    con = build(lake, tmp_path, select=dbt_select, tests=False)
    rows = {
        r[0]: r[1:]
        for r in con.execute(
            "select shot_id, user_id, coffee_id, roast_date, grinder_name, grind_position, source from fct_shot"
        ).fetchall()
    }
    assert rows["old1"] == ("owner", f"{rid}:A", None, None, None, None)  # unchanged; the owner's
    assert rows["old2"][:2] == ("owner", None)
    # The bag supplies the roast date; the grinder its name and scale.
    assert rows["new1"] == ("u1", f"{rid}:A", date(2026, 10, 15), "DF64 V2", round(10 / 90, 3), "app")
    dial = con.execute(
        "select user_id, grinder_name, shots, best_grind from mart_dial_in where grain = 'coffee' order by 1, 2"
    ).fetchall()
    assert dial == [("owner", None, 1, 12.0), ("owner", None, 1, 12.0), ("u1", "DF64 V2", 2, 10.0)]
    assert con.execute("select count(*) from dim_equipment").fetchone()[0] == 1
    # One row per bag: its shots, the best one, and days off roast at the first and last shot.
    assert con.execute(
        "select user_id, bag_id, coffee_id, shot_count, best_shot_id, best_rating, days_off_roast_first,"
        " days_off_roast_last, shots_in_window from mart_bag"
    ).fetchall() == [("u1", "b1", f"{rid}:A", 2, "new1", 5, 8, 8, 2)]


@for_models("+fct_shot")
def test_only_old_shot_files_still_build(lake, tmp_path, dbt_select):
    """A lake whose shots all predate the app's columns: the v2 schema file supplies them as null."""
    from .lakehelp import old_shot

    old_shot(lake, "old1", "2026-10-20", coffee_freetext="x")
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    assert con.execute("select shot_id, user_id, grinder_id, bag_id from fct_shot").fetchall() == [
        ("old1", "owner", None, None)
    ]


@for_models("+stg_shots")
def test_load_shots_and_stg_shots_keep_the_same_shots(lake, tmp_path, dbt_select):
    """The app's reader (shots.load_shots) and dbt (stg_shots) agree on which shots stand: a null deleted retracts
    nothing in either, a true one retracts in both."""
    from coffeedata.shots import load_shots

    from .lakehelp import old_shot

    old_shot(lake, "plain", "2026-10-20", coffee_freetext="x")
    old_shot(lake, "null_deleted", "2026-10-20", coffee_freetext="x", deleted=None)
    old_shot(lake, "retracted", "2026-10-20", coffee_freetext="x", deleted=True)
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    in_dbt = sorted(r[0] for r in con.execute("select shot_id from stg_shots").fetchall())
    assert in_dbt == sorted(s.shot_id for s in load_shots(lake)) == ["null_deleted", "plain"]


RELEASE_SEL = (
    "+dim_coffee",
    "+dim_roaster",
    "+fct_price_event",
    "+mart_market",
    "+mart_new_arrivals",
    "+public_coffee",
    "+public_roaster",
    "+public_price_event",
    "+public_market_weekly",
)


def test_site_has_no_shots(lake, tmp_path):
    from coffeedata import site

    from .lakehelp import old_shot

    run(lake, "2026-10-19", "onyxcoffeelab.com", [product("A")])
    old_shot(lake, "secretshot", "2026-10-20", coffee_freetext="Private Blend", notes="kitchen notes")
    build(lake, tmp_path, select=(*RELEASE_SEL, "+fct_shot"), tests=False).close()
    out = site.build(tmp_path / "coffee.duckdb", tmp_path / "site")
    # Every file the site writes (landing, catalog, legal pages, icons): none carries a shot's data. (The landing
    # page does mention that shots can be logged through the MCP server.) Read as bytes: the icons are PNGs.
    text = "".join(
        p.read_bytes().decode(errors="replace") for p in out.parent.rglob("*") if p.is_file()
    ).lower()
    assert not any(w in text for w in ("secretshot", "private blend", "kitchen notes", "rated "))
    assert "rating by brew ratio" not in text and "recent shots" not in text


def test_site_has_a_launch_page_and_the_catalog_app(lake, tmp_path, monkeypatch):
    from coffeedata import site

    monkeypatch.setenv("PUBLIC_EXPORT_URL", "hf://datasets/someone/us-coffee-market")
    probe(lake, "2026-10-11", "onyxcoffeelab.com")
    run(lake, "2026-10-12", "onyxcoffeelab.com", [product("A")])
    evil = product("E") | {"url": "javascript:alert(1)"}
    blend = product("H", title="House Blend Coffee")
    run(lake, "2026-10-19", "onyxcoffeelab.com", [product("A", price=22.0), product("B"), evil, blend])
    con = build(lake, tmp_path, select=RELEASE_SEL, tests=False)
    # The unsafe link is dropped in the model, so the public tables, exports and MCP server never see it.
    assert con.execute("select url from dim_coffee where title = 'Coffee E Roast'").fetchone() == (None,)
    assert con.execute(
        "select count(*) from public_coffee where coffee_name = 'Coffee E Roast'"
    ).fetchone() == (0,)
    # what the process chart's note counts as left out (single origins only)
    left = con.execute(
        "select count(*) filter (where is_blend), count(*) filter (where not is_blend and origin_country is null) "
        "from dim_coffee where is_retail_current and in_stock"
    ).fetchone()
    con.close()

    out = tmp_path / "site"
    site.build(tmp_path / "coffee.duckdb", out)
    landing = (out / "index.html").read_text()
    assert 'href="catalog/"' in landing
    assert "https://huggingface.co/datasets/someone/us-coffee-market" in landing
    assert "hf://datasets/someone/us-coffee-market/data/public_coffee.parquet" in landing
    assert "Coffee B Roast" in landing  # a new arrival
    assert 'href="../"' in (out / "catalog" / "index.html").read_text()
    # the process chart's note counts what it leaves out: here one blend and the coffees with no origin
    assert left == (1, 3), left  # A, B and E have no origin
    assert (
        "leaves out 1 blend and 3 coffees with no known origin that are in stock"
        in (out / "catalog" / "index.html").read_text()
    )
    deletion = (out / "delete-account" / "index.html").read_text()
    assert "Open email request" in deletion and "30 days" in deletion
    assert f"mailto:{site.support_email()}?subject=Delete" in deletion
    assert "Content-Security-Policy" in deletion
    # The favicon on every page, served from the site root; the old inline bean is gone.
    for page in ("", "catalog/", "privacy/", "terms/", "bot/"):
        root = "../" if page else ""
        html = (out / page / "index.html").read_text()
        for icon in ("favicon.svg", "favicon-64.png", "apple-touch-icon.png"):
            assert f'href="{root}{icon}"' in html
        assert "data:image/svg+xml" not in html
    for f in ("favicon.svg", "favicon-64.png", "apple-touch-icon.png", "mark-1024.png"):
        assert (out / f).read_bytes() == (site.STATIC / f).read_bytes()
    # RFC 9116's place for it, kept in the Pages artifact by include-hidden-files (tests/test_workflow_secrets.py).
    assert "Contact: https://github.com/" in (out / ".well-known" / "security.txt").read_text()
    # include-hidden-files ships every dot entry, so the only ones are security.txt and its folder.
    dots = sorted(
        str(p.relative_to(out))
        for p in out.rglob("*")
        if any(x.startswith(".") for x in p.relative_to(out).parts)
    )
    assert dots == [".well-known", ".well-known/security.txt"]
    # The app's beta: sign in and request an invite from the launch page and the catalog; requests are an email,
    # since the static site collects nothing.
    for html in (landing, (out / "catalog" / "index.html").read_text()):
        assert 'href="https://app.registry.coffee/signin"' in html
        assert 'href="mailto:support@registry.coffee?subject=registry.coffee%20beta%20invite"' in html
        assert "<form" not in html
        assert "Nothing you log appears on this site." in html  # and no promise beyond that
    assert '<a class="mark-word serif" href="./" aria-current="page">' in landing
    # "Updated" is the last fetch, not the build time, so a template-only redeploy doesn't freshen it.
    assert "Updated 2026-10-19 12:00 UTC" in (out / "catalog" / "index.html").read_text()
    for page, heading in (("privacy", "Privacy Policy"), ("terms", "Terms of Use")):
        html = (out / page / "index.html").read_text()
        assert f'<h1 class="serif">{heading}</h1>' in html and f"Last updated {site.LEGAL_UPDATED}" in html
        assert "Content-Security-Policy" in html and "support@registry.coffee" in html
        assert f'href="{page}/"' in landing
        assert f'href="../{page}/"' in (out / "catalog" / "index.html").read_text()
    assert "State of Michigan" in (out / "terms" / "index.html").read_text()
    # /bot, the page the crawler's User-Agent links to: who we are, what and when we crawl, how to opt out, contact
    bot = (out / "bot" / "index.html").read_text()
    assert '<h1 class="serif">RegistryCoffeeBot</h1>' in bot and "Content-Security-Policy" in bot
    assert "RegistryCoffeeBot/1.0 (+https://registry.coffee/bot; support@registry.coffee)" in bot
    assert "on Mondays" in bot and "Crawl-delay" in bot and "up to 60 seconds" in bot and "Retry-After" in bot
    assert "User-agent: RegistryCoffeeBot\nDisallow: /" in bot
    # opt-out is robots.txt or email: the issue form only acts on the owner's own issues (issue-forms.yml)
    assert "add-roaster.yml" not in bot and "at least 1 second apart" in bot and "platform" in bot
    assert 'href="mailto:support@registry.coffee"' in bot
    assert 'href="bot/"' in landing and 'href="../bot/"' in (out / "privacy" / "index.html").read_text()
    # sitemap.xml lists every page the site writes
    written = sorted(str(p.parent.relative_to(out)) for p in out.rglob("index.html"))
    assert written == sorted((page.rstrip("/") or ".") for page in site.PAGES)
    catalog = json.loads((out / "catalog" / "catalog.json").read_text())
    assert catalog["rows"]
    app = (out / "catalog" / "index.html").read_text()
    for html in (landing, app):
        assert "javascript:" not in html
        assert "Content-Security-Policy" in html and "script-src 'sha256-" in html
    assert None in [r[catalog["columns"].index("url")] for r in catalog["rows"]]  # the javascript: link


def test_site_shows_only_the_public_roasters(lake, tmp_path):
    """The site lists the same roasters as public_roaster: a roaster known only from OpenStreetMap (ODbL) or opted
    out appears nowhere on it, not in the catalog JSON, the new arrivals, the charts or the counts."""
    from coffeedata import site

    now = datetime(2026, 10, 1, tzinfo=UTC)
    lake.write(
        "registry",
        "registry/source=osm/x.parquet",
        [{"added_at": now, "source": "osm", "roaster_id": "osmonly.coffee", "name": "OSM Only"}],
    )
    lake.write(
        "registry",
        "registry/source=manual/y.parquet",
        [{"added_at": now, "source": "manual", "roaster_id": "vividcoffee.com", "opted_out": True}],
    )
    for rid, title in (
        ("onyxcoffeelab.com", "Geometry Ethiopia"),
        ("osmonly.coffee", "Odbl Secret Kenya"),
        ("vividcoffee.com", "Optedout Ethiopia"),
    ):
        probe(lake, "2026-10-18", rid)
        run(lake, "2026-10-19", rid, [product("A", title=title)])
        run(lake, "2026-10-26", rid, [product("A", 22.0, title=title), product("N", title=f"{title} New")])
    con = build(
        lake,
        tmp_path,
        select=RELEASE_SEL,
        tests=False,
        build_id="20261027T060000-abcdef",
        as_of_run="2026-10-26",
        **ANY_RUN,
    )
    # The OSM-only roaster's coffees are in dim_coffee (the private lake); only public_roaster leaves it out.
    assert (
        con.execute("select count(*) from dim_coffee where roaster_id = 'osmonly.coffee'").fetchone()[0] == 2
    )
    assert {r[0] for r in con.execute("select roaster_id from public_roaster").fetchall()} == {
        "onyxcoffeelab.com"
    }
    con.close()

    out = tmp_path / "site"
    site.build(tmp_path / "coffee.duckdb", out)
    catalog = json.loads((out / "catalog" / "catalog.json").read_text())
    roasters = {r[catalog["columns"].index("coffee_id")].split(":")[0] for r in catalog["rows"]}
    assert roasters == {"onyxcoffeelab.com"}
    # Read as bytes: the icons are PNGs.
    text = "".join(p.read_bytes().decode(errors="replace") for p in out.rglob("*") if p.is_file()).lower()
    assert "geometry ethiopia new" in text  # onyx's new arrival is there
    for word in ("osmonly", "osm only", "odbl secret", "vividcoffee", "optedout"):
        assert word not in text, word
    # The release this site shows, in the catalog's header and the Dataset JSON-LD.
    assert catalog["release"] == {
        "release_build_id": "20261027T060000-abcdef",
        "release_run_date": "2026-10-26",
        "contract": f"coffee-data-public-catalog@{public_contract_version()}",
        "license": "CDLA-Permissive-2.0",
        "license_url": "https://github.com/jtouley/coffee-data-tracker/blob/main/licenses/CDLA-Permissive-2.0.txt",
    }
    assert list(catalog) == ["release", "columns", "rows"]
    landing = (out / "index.html").read_text()
    assert '"version":"20261027T060000-abcdef"' in landing and '"dateModified":"2026-10-26"' in landing


def test_site_catalog_adds_the_roasters_city_after_mains_columns(lake, tmp_path):
    """catalog.json is a published download, so it only gains columns: main's columns stay first, in their order, and
    roaster_id and roaster_city (public_roaster's city, as stored) follow. The page fetches catalog.json?b=<a hash of the
    file>, so a new page never reads a cached older file."""
    from coffeedata import site

    for rid in ("onyxcoffeelab.com", "1802roasters.com"):
        run(lake, "2026-10-19", rid, [product("A"), product("B")])
    build(
        lake,
        tmp_path,
        select=RELEASE_SEL,
        tests=False,
        build_id="20261020T060000-abcdef",
        as_of_run="2026-10-19",
        **ANY_RUN,
    ).close()
    out = tmp_path / "site"
    site.build(tmp_path / "coffee.duckdb", out)
    catalog = json.loads((out / "catalog" / "catalog.json").read_text())
    assert list(catalog) == ["release", "columns", "rows"]
    assert catalog["columns"] == [
        "coffee_id", "roaster_name", "roaster_state", "title", "url", "origin_country", "process", "roast_level",
        "tasting_notes", "price_per_100g", "min_price_usd", "in_stock", "catalog_status", "first_seen",
        "roaster_id", "roaster_city",
    ]  # fmt: skip
    cols = catalog["columns"]
    got = {tuple(r[cols.index(c)] for c in ("coffee_id", "roaster_id", "roaster_name", "roaster_state", "roaster_city"))
           for r in catalog["rows"]}  # fmt: skip
    # The fixture registry has no city for 1802 Roasters: left empty, not guessed.
    assert got == {
        ("onyxcoffeelab.com:A", "onyxcoffeelab.com", "Onyx Coffee Lab", "AR", "Rogers"),
        ("onyxcoffeelab.com:B", "onyxcoffeelab.com", "Onyx Coffee Lab", "AR", "Rogers"),
        ("1802roasters.com:A", "1802roasters.com", "1802 Roasters", "CA", None),
        ("1802roasters.com:B", "1802roasters.com", "1802 Roasters", "CA", None),
    }
    page = (out / "catalog" / "index.html").read_text()
    # The page asks for its own file by a hash of it, so a new page never gets a cached older one.
    key = hashlib.sha256((out / "catalog" / "catalog.json").read_bytes()).hexdigest()[:12]
    assert f'fetch("catalog.json?b={key}")' in page
    assert '<select id="state" aria-label="Roaster state (number of roasters)">' in page
    assert '<p class="note" id="count" role="status">' in page
    assert '"MI": "Michigan"' in page and '["west virginia", "WV"]' in page
    # The Dataset JSON-LD describes the download as it is.
    assert "plus roaster_city" in page


def test_the_sites_single_origin_definition_selects_public_market_weeklys_coffees(lake, tmp_path):
    """site.SINGLE_ORIGIN, over the site's coffees, selects the same coffees public_market_weekly counts, cell for
    cell, through every way a coffee leaves it: delisted, archived, wholesale, a blend, unknown origin (a sold-out
    one stays). This lake has no chain roaster: the site leaves chains out, the table doesn't yet. So the page's origin count and its charts are the published table's, and a blend's origin list
    ("Colombia, Brazil") is not an origin country."""
    from coffeedata import site

    rid = "onyxcoffeelab.com"
    archived = product("A", title="Guatemala Huehuetenango", available=False) | {"tags": ["Archive"]}
    products = [
        product("K", title="Kenya Kamwangi AA Washed"),
        product("E", title="Ethiopia Guji Natural", available=False),
        product("B", title="Colombia Brazil House Blend"),
        product("U", title="House Roast"),
        product("W", title="Wholesale Kenya Kiambu 5LB"),
        archived,
    ]
    probe(lake, "2026-10-11", rid)
    run(lake, "2026-10-12", rid, [*products, product("D", title="Colombia Huila Washed")])
    run(lake, "2026-10-19", rid, products)
    lake.write_partition(
        "enrichments",
        "2026-10-19",
        "llm1",
        [
            {
                "extracted_at": datetime(2026, 10, 19, 12, tzinfo=UTC),
                "roaster_id": rid,
                "product_id": "B",
                "body_hash": "bB",
                "method": "llm",
                "needs_llm": False,
                "origin_country": "Colombia, Brazil",
                "is_blend": True,
            }
        ],
    )
    con = build(lake, tmp_path, select=RELEASE_SEL, tests=False)
    # Each way out is really in the fixture.
    got = {
        r[0]: r[1:]
        for r in con.execute(
            "select product_id, is_listed, catalog_status, is_wholesale, is_blend, origin_country from dim_coffee"
        ).fetchall()
    }
    assert got["D"][0] is False and got["A"][1] == "archived" and got["W"][2] is True
    assert got["B"][3] is True and got["U"][4] is None and got["E"][1] == "sold_out"
    cells = "select origin_country, coalesce(process, 'unknown'), count(*), count(*) filter (where in_stock)"
    site.open_views(con)
    by_site = con.execute(f"{cells} from site_coffee where {site.SINGLE_ORIGIN} group by all").fetchall()
    by_table = con.execute(
        "select origin_country, process, coffees, in_stock from public_market_weekly"
    ).fetchall()
    assert sorted(by_site) == sorted(by_table) and {r[0] for r in by_table} == {"Kenya", "Ethiopia"}
    con.close()
    out = tmp_path / "site"
    site.build(tmp_path / "coffee.duckdb", out)
    landing = (out / "index.html").read_text()
    assert re.search(r'<div class="n">2</div><div class="l">origin countries</div>', landing)
    assert re.search(r'<div class="n">4</div><div class="l">coffees listed</div>', landing)  # K, E, B, U
    assert "Kenya: 1 coffees in stock" in landing and "Colombia, Brazil" not in landing
    # The catalog page's process chart counts the same in-stock single origins as the landing's origin chart.
    # Once in each of the chart's two drawings (wide and narrow).
    assert re.findall(r": (\d+) coffees in stock", (out / "catalog" / "index.html").read_text()) == ["1", "1"]


# A release's vars without the run checks (the fixture registry lists roasters these lakes never fetch).
ANY_RUN = {"min_attempted_share": 0, "min_ok_share": 0}


def public_contract_version() -> str:
    import yaml

    return str(yaml.safe_load((ROOT / "contracts" / "public-catalog.odcs.yaml").read_text())["version"])


def test_public_export_describes_its_release(lake, tmp_path):
    """manifest.json names the release, contract and licence, and each file's sha256 and row count."""
    import hashlib

    from coffeedata import public

    run(lake, "2026-10-26", "onyxcoffeelab.com", [product("A"), product("B", 18.0)])
    build(
        lake,
        tmp_path,
        select=RELEASE_SEL,
        tests=False,
        build_id="20261027T060000-abcdef",
        as_of_run="2026-10-26",
        **ANY_RUN,
    ).close()
    out = public.export(tmp_path / "coffee.duckdb", str(tmp_path / "public"))
    manifest = json.loads((tmp_path / "public" / "manifest.json").read_text())
    assert manifest["release_build_id"] == out["release_build_id"] == "20261027T060000-abcdef"
    assert manifest["release_run_date"] == "2026-10-26" and manifest["as_of_run"] == "2026-10-26"
    assert manifest["contract"] == {"id": "coffee-data-public-catalog", "version": public_contract_version()}
    assert manifest["license"]["id"] == "CDLA-Permissive-2.0" and manifest["license"]["url"].endswith(
        "/licenses/CDLA-Permissive-2.0.txt"
    )
    assert sorted(manifest["files"]) == sorted(f"{t}.parquet" for t in public.PUBLIC_TABLES)
    for name, f in manifest["files"].items():
        data = (tmp_path / "public" / name).read_bytes()
        assert f["sha256"] == hashlib.sha256(data).hexdigest()
        assert f["rows"] == manifest["tables"][name.removesuffix(".parquet")]
        assert (
            f["rows"]
            == duckdb.connect().execute(f"select count(*) from '{tmp_path / 'public' / name}'").fetchone()[0]
        )
    assert manifest["files"]["public_coffee.parquet"]["rows"] == 2


@pytest.mark.parametrize(
    "url, ok",
    [
        ("https://onyxcoffeelab.com/products/geometry", True),
        ("http://x.coffee/p?id=1", True),
        ("javascript:alert(1)", False),
        ("JAVASCRIPT:alert(1)", False),
        ("data:text/html,hi", False),
        ('https://x.com/"><script>', False),
        ("https://x.com/a\n", False),
        ("https://x.com/farmer's-reserve", True),
        (None, False),
    ],
)
def test_safe_url(url, ok):
    from coffeedata import site

    assert site.safe_url(url) == (url if ok else None)


def test_site_links_without_a_public_hf_dataset(monkeypatch):
    from coffeedata import site

    assert site.links("s3://bucket/coffee", "https://example.org/")["dataset"] is None
    assert site.links("hf://datasets/a/b@main")["dataset"] == "https://huggingface.co/datasets/a/b"
    monkeypatch.setenv("APP_URL", "https://app.staging.example/")
    assert site.links()["signin"] == "https://app.staging.example/signin"


def _landing(**reach) -> str:
    from coffeedata import site

    env = site.environment()
    return env.get_template("landing.html").render(
        totals={"coffees": 1, "in_stock": 1, "roasters": 1},
        registry=1,
        reach={"origins": 1, "states": 1, "has_dc": False, "has_pr": False} | reach,
        week={"new": 0, "price_changes": 0, "removed": 0},
        new=[],
        charts={"origins": ""},
        links=site.links("", None),
        public_tables=4,
        generated="today",
        usage=site.usage("landing"),
    )


@pytest.mark.parametrize(
    "states, has_dc, has_pr, text",
    [
        (50, True, True, "across 50 states, DC and Puerto Rico."),
        (50, True, False, "across 50 states and DC."),
        (50, False, False, "across 50 states."),
        (1, False, False, "across 1 state."),
    ],
)
def test_landing_counts_dc_and_puerto_rico_apart_from_the_states(states, has_dc, has_pr, text):
    assert text in _landing(states=states, has_dc=has_dc, has_pr=has_pr)


def test_landing_hides_the_query_section_without_a_hugging_face_export():
    # No PUBLIC_EXPORT_URL (or one that isn't hf://): no path to query, so no "Query it from anywhere" and no
    # placeholder path a reader could copy.
    html = _landing()
    assert "Query it from anywhere" not in html and "hf://" not in html and "&lt;owner&gt;" not in html


def test_csp_needs_somewhere_to_go():
    from coffeedata import site

    assert "Content-Security-Policy" in site.with_csp('<head><meta charset="utf-8"></head><script>x</script>')
    with pytest.raises(ValueError):
        site.with_csp("<head><meta charset=utf-8></head>")


def test_site_icons_are_same_origin_under_the_csp(monkeypatch):
    """The favicon and the link-preview image are files on the site, so img-src 'self' covers them: no data: icon,
    nothing third-party, and the CSP itself is unchanged."""
    import re

    from coffeedata import site

    monkeypatch.delenv("SITE_URL", raising=False)
    html = site.with_csp(_landing())
    assert "img-src 'self' data:;" in html
    icons = re.findall(r'<link rel="(?:icon|apple-touch-icon)" href="([^"]+)"', html)
    assert icons == ["favicon-64.png", "favicon.svg", "apple-touch-icon.png"]
    assert all((site.STATIC / i).is_file() for i in icons)
    # og:image must be absolute for link previews; it's the site's own file.
    assert '<meta property="og:image" content="https://registry.coffee/mark-1024.png">' in html
    assert (site.STATIC / "favicon.svg").read_text().startswith('<svg xmlns="http://www.w3.org/2000/svg"')


@pytest.mark.parametrize(
    "url",
    ["hf://datasets/a/b", "hf://datasets/a/b@main", "hf://datasets/a/b/data", "hf://datasets/a/b/"],
)
def test_hf_repo_id(url):
    from coffeedata import public

    assert public.hf_repo_id(url) == "a/b"


def test_every_roaster_status_has_a_coverage_label():
    """A status added to dim_roaster without a label would silently drop out of the coverage table."""
    import re

    from coffeedata import site

    # dim_roaster's status is decided in dec_roaster_crawl, and dec_roaster_state adds alias
    decisions = ROOT / "dbt" / "models" / "decisions"
    sql = "".join((decisions / f"{m}.sql").read_text() for m in ("dec_roaster_crawl", "dec_roaster_state"))
    statuses = set(re.findall(r"(?:then|else) '(\w+)'", sql))
    assert statuses and statuses == set(site.STATUS_LABELS)


def test_states_are_the_fifty():
    from coffeedata import site

    assert len(site.STATES) == 50 and "DC" not in site.STATES and "PR" not in site.STATES


def test_a_screen_written_twice_keeps_one_row_and_the_build_passes(lake, tmp_path):
    """#208's review (H1): a flush retried after a partial write wrote one screen twice, under two batches, and the
    build then failed three unique tests (stg_screens, int_screen_features, int_screen_home), so the release wasn't
    served. Raw can't be rewritten, so stg_screens keeps the first copy."""
    run(lake, "2026-10-19", "onyxcoffeelab.com", [product("A")])
    at = datetime(2026, 12, 2, 7, tzinfo=UTC)
    row = {"run_date": at.date(), "screen_id": "s1", "screened_at": at, "roaster_id": "made-up.test", "state": "MI",
           "status": "ok", "platform": "other", "page_full": False, "page_timeout": False, "home_text": "Hello"}  # fmt: skip
    for batch in ("20261202T070000-aaaaaa", "20261202T071000-bbbbbb"):
        lake.write_partition("screens", "2026-12-02", batch, [row | {"batch_id": batch}])
    guards = (
        "unique_key_stg_screens_screen_id",
        "unique_key_int_screen_features_screen_id",
        "unique_key_int_screen_home_screen_id",
    )
    con = build(lake, tmp_path, select=("+screen_scores", *guards))
    assert_guards_passed(tmp_path / "target", set(guards))
    kept = con.execute("select count(*), min(batch_id) from stg_screens").fetchone()
    assert kept == (1, "20261202T070000-aaaaaa")
    assert con.execute("select count(*) from screen_scores").fetchone() == (1,)


@for_models("+screen_scores")
def test_screen_scores_shows_claudes_decision_and_never_applies_it(lake, tmp_path, dbt_select):
    """screen_verdict.py: Claude's decision on an undecided place reaches screen_scores (verdict, verdict_reason,
    verdict_model) for the configured model and prompt version only, and the tier stays the rules' (Suggested stays
    off until the design's sealed evaluation)."""
    run(lake, "2026-10-19", "onyxcoffeelab.com", [product("A")])
    at = datetime(2026, 12, 2, 7, tzinfo=UTC)
    lake.write_partition("screens", "2026-12-02", "20261202T070000-aaaaaa", [
        {"run_date": at.date(), "batch_id": "20261202T070000-aaaaaa", "screen_id": "s1", "screened_at": at,
         "roaster_id": "made-up.test", "state": "MI", "status": "ok", "platform": "shopify", "page_full": False,
         "page_timeout": False, "home_text": "Hello"}])  # fmt: skip
    lake.write_partition("screen_products", "2026-12-02", "20261202T070000-aaaaaa", [
        {"screen_id": "s1", "roaster_id": "made-up.test", "product_id": "1", "title": "House Blend Coffee",
         "vendor": "made-up", "product_type": "Coffee", "tags": [], "variants": [{"title": "12 oz", "grams": 340,
         "price": 18.0, "currency": "USD", "available": True}]}])  # fmt: skip
    verdict = {"decided_at": at, "screen_id": "s1", "roaster_id": "made-up.test", "evidence_hash": "e",
               "label": "roaster_online", "reason": "Its own bags."}  # fmt: skip
    lake.write_partition("screen_verdicts", "2026-12-02", "v1", [
        verdict | {"model": "m", "definition": "d1"},
        verdict | {"model": "m", "definition": "d0", "label": "not_roaster", "reason": "An older prompt."}])  # fmt: skip
    con = build(
        lake,
        tmp_path,
        select=dbt_select,
        tests=False,
        screen_verdict_model="m",
        screen_verdict_definition="d1",
    )
    row = con.execute(
        "select tier, decided_by, verdict_model, verdict, verdict_reason from screen_scores"
    ).fetchone()
    assert row == ("review", "rules", "m", "roaster_online", "Its own bags.")
    con.close()
    con = build(lake, tmp_path, select=dbt_select, tests=False)  # no model configured: no decision shown
    assert con.execute("select verdict, verdict_model from screen_scores").fetchone() == (None, None)


def test_dbt_unit_tests(lake, tmp_path):
    """dbt's unit tests (dbt/models/unit_tests.yml): the suspect-run rule, each kind of price event, tag decoding, the
    partial and challenged runs the fetch-health check reads, the dial-in and verdict tie rules, one canonical roaster
    per store, product_decisions' latest record, the guard and readiness (dec_catalog_decided), and the roaster
    screen's features and latest screen. They read
    hand-written rows, but dbt reads the column types of their inputs from built tables, so a small lake is built
    first."""
    run(lake, "2026-10-19", "onyxcoffeelab.com", [product("A")])
    build(lake, tmp_path, tests=False).close()
    r = run_dbt(lake, tmp_path, "test", "--select", "test_type:unit", "--exclude", "tag:suspected_bug")
    assert r.returncode == 0, r.stdout[-4000:]
    assert "PASS=154 " in r.stdout


def test_keyword_filters_reach_the_build_through_its_snapshot_only(lake, tmp_path, monkeypatch):
    """A snapshot's keyword filter (var prefilter_path, written by decisions.write_prefilter) excludes a product the
    rules call coffee, names itself in the reason, and eval_prefilter counts it as newly excluded; a filter the
    served build already had is not new. The build reads no database: an admin database URL that can't be reached
    changes nothing."""
    from coffeedata import decisions

    monkeypatch.setenv("ADMIN_DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    run(lake, "2026-10-19", "onyxcoffeelab.com",
        [product("A", title="Ethiopia Apron Roast"), product("B", title="Kenya Roast"),
         product("C", title="Linen Bag Roast")])  # fmt: skip
    now = {"prefilter": [{"phrase": "apron", "field": "title"}, {"phrase": "linen", "field": "title"}]}
    was = {"prefilter": [{"phrase": "linen", "field": "title"}]}
    path = decisions.write_prefilter(now, was, tmp_path / "prefilter.parquet")
    sel = ("+dim_coffee", "+product_decisions", "+eval_prefilter_summary")
    con = build(lake, tmp_path, select=sel, tests=False, prefilter_path=str(path))
    got = dict(con.execute("select title, reason from product_decisions").fetchall())
    assert got["Ethiopia Apron Roast"] == "excluded:keyword:title:apron"
    assert (
        got["Linen Bag Roast"] == "excluded:keyword:title:linen"
        and got["Kenya Roast"] != got["Linen Bag Roast"]
    )
    assert {r[0] for r in con.execute("select title from dim_coffee").fetchall()} == {"Kenya Roast"}
    summary = con.execute("select products, claude_coffee, claude_not_coffee, no_verdict from eval_prefilter_summary "
                          "where direction = 'excluded'").fetchone()  # fmt: skip
    assert summary == (
        1,
        0,
        0,
        1,
    )  # only the new filter's product; no verdicts in this lake: not seen by Claude
    assert con.execute("select direction, title, prefilter, claude from eval_prefilter").fetchall() == [
        ("excluded", "Ethiopia Apron Roast", "keyword:title:apron", "no_verdict")]  # fmt: skip
    # removing the served "linen" gives "Linen Bag Roast" back, as coffee by the rules
    path = decisions.write_prefilter({"prefilter": []}, was, tmp_path / "prefilter.parquet")
    con.close()
    con = build(lake, tmp_path, select=sel, tests=False, prefilter_path=str(path))
    assert con.execute("select direction, title, is_coffee_after from eval_prefilter").fetchall() == [
        ("restored", "Linen Bag Roast", True)]  # fmt: skip
    assert con.execute("select products, back_in_catalog from eval_prefilter_summary where direction = 'restored'"
                       ).fetchone() == (1, 1)  # fmt: skip
    con.close()
    # no file: no filters, and the summary still says so
    con = build(lake, tmp_path, select=sel, tests=False)
    assert con.execute(
        "select count(*) from product_decisions where reason like 'excluded:keyword:%'"
    ).fetchone() == (0,)
    assert con.execute("select direction, products from eval_prefilter_summary order by 1").fetchall() == [
        ("excluded", 0), ("restored", 0)]  # fmt: skip


def test_public_files_are_written_in_key_order(lake, tmp_path):
    from coffeedata import public

    for rid in ("onyxcoffeelab.com", "counterculturecoffee.com"):
        run(lake, "2026-10-19", rid, [product("B", 18.0), product("A"), product("C")])
        run(lake, "2026-10-26", rid, [product("C", 25.0), product("A", 22.0), product("D")])
    build(lake, tmp_path, select=RELEASE_SEL, tests=False).close()
    first = public.export(tmp_path / "coffee.duckdb", str(tmp_path / "one"))
    public.export(tmp_path / "coffee.duckdb", str(tmp_path / "two"))
    for t in public.PUBLIC_TABLES:
        a, b = (tmp_path / d / f"{t}.parquet" for d in ("one", "two"))
        assert a.read_bytes() == b.read_bytes(), t  # the same release, the same file
    path = tmp_path / "one" / "public_price_event.parquet"
    cur = duckdb.connect().execute(f"select run_date, coffee_id, variant_id, event from '{path}'")
    events = cur.fetchall()
    assert len(events) == first["tables"]["public_price_event"] > 4 and events == sorted(events)


def _rows(con, table):
    return con.execute(f"select * from {table} order by all").fetchall()


def test_the_same_lake_always_builds_the_same_tables(lake, tmp_path):
    """Idempotent builds: nothing in the marts depends on when or how often the build runs."""
    probe(lake, "2026-10-18", "onyxcoffeelab.com")
    run(lake, "2026-10-19", "onyxcoffeelab.com", [product("A"), product("B", 18.0)])
    run(lake, "2026-10-26", "onyxcoffeelab.com", [product("A", 22.0)])
    first = build(lake, tmp_path / "one")
    second = build(lake, tmp_path / "two")
    for table in ("dim_coffee", "fct_price_event", "mart_market", "public_coffee", "public_price_event"):
        assert _rows(first, table) == _rows(second, table), table


@for_models("+dim_coffee", "+fct_price_event")
def test_classification_comes_from_the_current_rules_not_the_stored_flag(lake, tmp_path, dbt_select):
    """A rules fix reaches every past week: the flag and attributes stored at fetch time are ignored."""
    rid = "onyxcoffeelab.com"
    probe(lake, "2026-10-18", rid)
    part = product(
        "P", title="La Marzocco (T.1.054) Tube, Valve To Discharge | Fits Mistral"
    )  # stored: coffee
    bean = product("K", coffee=False, title="Kenya Kamwangi AA Washed")  # stored: not coffee
    mocha = product("M", title="Mocha Java Blend")
    run(lake, "2026-10-19", rid, [part, bean, mocha])
    # An enrichment row from older rules said Mocha Java was from Indonesia.
    lake.write_partition(
        "enrichments",
        "2026-10-19",
        "old",
        [
            {
                "extracted_at": datetime(2026, 10, 19, 12, tzinfo=UTC),
                "roaster_id": rid,
                "product_id": "M",
                "body_hash": "bM",
                "method": "rules",
                "needs_llm": False,
                "origin_country": "Indonesia",
                "is_blend": False,
            }
        ],
    )
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    got = dict(con.execute("select product_id, origin_country from dim_coffee").fetchall())
    assert got == {"K": "Kenya", "M": None}
    events = {r[0] for r in con.execute("select coffee_id from fct_price_event").fetchall()}
    assert events == {f"{rid}:K", f"{rid}:M"}
    assert con.execute("select is_blend from dim_coffee where product_id = 'M'").fetchone() == (True,)


@for_models("+dim_coffee")
def test_claudes_extraction_still_overrides_the_rules(lake, tmp_path, dbt_select):
    rid = "onyxcoffeelab.com"
    probe(lake, "2026-10-18", rid)
    run(lake, "2026-10-19", rid, [product("A", title="House Espresso Roast")])
    lake.write_partition(
        "enrichments",
        "2026-10-19",
        "llm1",
        [
            {
                "extracted_at": datetime(2026, 10, 19, 12, tzinfo=UTC),
                "roaster_id": rid,
                "product_id": "A",
                "body_hash": "bA",
                "method": "llm",
                "needs_llm": False,
                "origin_country": "Brazil",
                "process": "natural",
                "is_blend": False,
            }
        ],
    )
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    assert con.execute("select origin_country, process, enrichment_method from dim_coffee").fetchone() == (
        "Brazil",
        "natural",
        "llm",
    )
    # Claude's row doesn't change what the rules said: they left it incomplete (prod-health's abstain:enrichment)
    assert con.execute("select rules_complete from dim_coffee").fetchone() == (False,)
    assert con.execute("select needs_llm from int_products where is_coffee").fetchone() == (True,)


def test_dim_coffee_maps_origins_to_iso(lake, tmp_path):
    """dim_coffee and the public tables carry the ISO 3166-1 short name and alpha-2 code (int_origin_country), the
    captured spelling stays in origin_country_raw, a list of several countries has no country (and leaves the market
    table), and the place a spelling names fills an empty origin_region. The site, built from the release tables
    alone, shows dbt's display name. An unmapped spelling warns and gets no country."""
    rid = "onyxcoffeelab.com"
    probe(lake, "2026-10-18", rid)
    titles = {"A": "Tanzania Peaberry", "B": "Cerrado Coffee Roast", "C": "Kona Extra Fancy", "D": "Duo Coffee Roast",
              "E": "Puerto Rico Yauco Selecto"}  # fmt: skip
    run(lake, "2026-10-19", rid, [product(k, title=t) for k, t in titles.items()])

    def llm(pid, origin, region=None):
        return {"extracted_at": datetime(2026, 10, 19, 12, tzinfo=UTC), "roaster_id": rid, "product_id": pid,
                "body_hash": f"b{pid}", "method": "llm", "needs_llm": False, "origin_country": origin,
                "origin_region": region, "process": "washed", "is_blend": False}  # fmt: skip

    lake.write_partition("enrichments", "2026-10-19", "llm1",
                         [llm("B", "Brasil"), llm("C", "Hawaii, Usa"), llm("D", "Colombia, Honduras")])  # fmt: skip
    con = build(lake, tmp_path, select=RELEASE_SEL, tests=False)
    got = {r[0]: r[1:] for r in con.execute(
        "select product_id, origin_country, origin_country_code, origin_country_raw, origin_region from dim_coffee"
    ).fetchall()}  # fmt: skip
    assert got == {
        "A": ("Tanzania, United Republic of", "TZ", "Tanzania", None),
        "B": ("Brazil", "BR", "Brasil", None),
        "C": ("United States", "US", "Hawaii, Usa", "Hawaii"),
        "D": (None, None, "Colombia, Honduras", None),
        "E": ("Puerto Rico", "PR", "Puerto Rico", None),
    }
    public = con.execute(
        "select origin_country, origin_country_code from public_coffee order by 1"
    ).fetchall()
    assert ("Brazil", "BR") in public and (None, None) in public
    cells = con.execute(
        "select distinct origin_country, origin_country_code from public_market_weekly"
    ).fetchall()
    assert sorted(cells) == [("Brazil", "BR"), ("Puerto Rico", "PR"), ("Tanzania, United Republic of", "TZ"),
                             ("United States", "US")]  # fmt: skip

    con.close()

    # The name the site shows comes from dbt (dim_coffee.origin_country_display; var origin_names, default common),
    # read from the served release: a database holding only the release tables, as quality.materialize writes it.
    from coffeedata import quality, site

    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    assert con.execute("select origin_country_display from dim_coffee where product_id = 'A'").fetchone() == (
        "Tanzania",
    )
    served = duckdb.connect(str(tmp_path / "served.duckdb"))
    for t in quality.RELEASE_TABLES:
        served.execute(f"create table {t} as select * from read_parquet('{_export(con, t, tmp_path)}')")
    served.close()
    con.close()
    out = site.build(tmp_path / "served.duckdb", tmp_path / "site").parent
    catalog = json.loads((out / "catalog" / "catalog.json").read_text())
    names = {r[catalog["columns"].index("origin_country")] for r in catalog["rows"]}
    # The page without its JSON-LD, which quotes the contract's column descriptions.
    html = re.sub(r"<script.*?</script>", "", (out / "index.html").read_text(), flags=re.S)
    assert "Tanzania" in names and "Tanzania, United Republic of" not in names and "Brazil" in names
    assert "Tanzania" in html and "United Republic" not in html

    # An unmapped spelling warns and is published without a country: it never holds back a release.
    later = llm("A", "Narnia") | {"extracted_at": datetime(2026, 10, 19, 13, tzinfo=UTC)}
    lake.write_partition("enrichments", "2026-10-19", "llm2", [later])
    con = build(lake, tmp_path / "unmapped", select=("+dim_coffee", "+origin_countries_are_mapped"))
    assert con.execute(
        "select origin_country, origin_country_code, origin_country_raw from dim_coffee where product_id = 'A'"
    ).fetchone() == (None, None, "Narnia")
    con.close()
    log = (tmp_path / "unmapped" / "logs" / "dbt.log").read_text()
    assert re.search(r"WARN 1 origin_countries_are_mapped", log), "the unmapped spelling must warn"


def test_dim_coffee_shows_one_spelling_per_origin_region(lake, tmp_path):
    """Spellings of one region that differ only in case, spacing, hyphens or accents show as one, within one origin
    country (the release on 2026-12-14 had "Sul de Minas", "Sul De Minas" and "Sul-de-Minas", "HueHueTenango" and
    "Huehuetenango", "Tarrazu" and "Tarrazú"): the spelling with the most accents, then the one most coffees carry,
    then a place name's capitalisation (particles in lower case), then fewer capitals. Never across countries.
    Claude's captured region stays in stg_enrichments.
    public_origin_regions_are_distinct fails the build when public_coffee shows two."""
    rid = "onyxcoffeelab.com"
    probe(lake, "2026-10-18", rid)
    regions = {"S1": ("Brazil", "Sul de Minas"), "S2": ("Brazil", "Sul de Minas"), "S3": ("Brazil", "Sul De Minas"),
               "S4": ("Brazil", "Sul-de-Minas"), "T1": ("Costa Rica", "Tarrazu"), "T2": ("Costa Rica", "Tarrazú"),
               "T3": ("Costa Rica", "Tarrazu"), "P1": ("Burundi", "Muyinga province"),
               "P2": ("Burundi", "Muyinga Province"),
               "M1": ("Guatemala", "Sierra De Las Minas"), "M2": ("Guatemala", "Sierra de Las Minas"),
               "B1": ("Honduras", "Santa Barbara"), "B2": ("Colombia", "Santa Bárbara"),
               "B3": ("Colombia, Honduras", "Santa barbara")}  # fmt: skip
    run(lake, "2026-10-19", rid, [product(k) for k in regions])
    lake.write_partition("enrichments", "2026-10-19", "llm1", [
        {"extracted_at": datetime(2026, 10, 19, 12, tzinfo=UTC), "roaster_id": rid, "product_id": pid,
         "body_hash": f"b{pid}", "method": "llm", "needs_llm": False, "origin_country": country,
         "origin_region": region, "process": "washed", "is_blend": False}
        for pid, (country, region) in regions.items()
    ])  # fmt: skip
    con = build(lake, tmp_path, select=("+dim_coffee", "+public_coffee", "+stg_enrichments"), tests=False)
    got = dict(con.execute("select product_id, origin_region from dim_coffee").fetchall())
    assert got == {"S1": "Sul de Minas", "S2": "Sul de Minas", "S3": "Sul de Minas", "S4": "Sul de Minas",
                   # the accented spelling, though more coffees carry the other
                   "T1": "Tarrazú", "T2": "Tarrazú", "T3": "Tarrazú",
                   # ties: a place name's capitalisation, particles in lower case after the first word
                   "P1": "Muyinga Province", "P2": "Muyinga Province",
                   "M1": "Sierra de Las Minas", "M2": "Sierra de Las Minas",
                   # three countries (no country is one of its own): three spellings
                   "B1": "Santa Barbara", "B2": "Santa Bárbara", "B3": "Santa barbara"}  # fmt: skip
    assert con.execute("select count(distinct origin_region) from public_coffee").fetchone() == (7,)
    raw = {r[0] for r in con.execute("select origin_region from stg_enrichments").fetchall()}
    # The captured value stays.
    assert {"Sul De Minas", "Sul-de-Minas", "Tarrazu", "Sierra De Las Minas"} <= raw
    con.close()

    # Two spellings of one region in one country's public rows fail the build.
    db = duckdb.connect(str(tmp_path / "coffee.duckdb"))
    db.execute(f"update public_coffee set origin_region = 'SUL DE MINAS' where coffee_id = '{rid}:S1'")
    db.close()
    r = run_dbt(lake, tmp_path, "test", "--select", "public_origin_regions_are_distinct")
    assert r.returncode != 0, r.stdout[-3000:]
    assert re.search(r"FAIL 1 public_origin_regions_are_distinct", r.stdout), r.stdout[-3000:]


def _export(con, table, tmp_path):
    """A release table as a parquet file, as a release in the lake holds it."""
    path = tmp_path / "release" / f"{table}.parquet"
    path.parent.mkdir(exist_ok=True)
    con.execute(f"copy {table} to '{path}' (format parquet)")
    return path


def test_wholesale_twins_stay_in_the_data_but_out_of_what_people_browse(lake, tmp_path, monkeypatch):
    from coffeedata import mcp_server, shots, site

    rid = "onyxcoffeelab.com"  # in the test seed list, so its coffees reach the public tables
    run(lake, "2026-10-19", rid, [product("OLD", title="Colombia Supremo")])
    run(lake, "2026-10-26", rid, [
        product("OLD", title="Colombia Supremo"),
        product("GUJI", title="Ethiopia Guji"),
        product("WGUJI", title="Wholesale - 5LB Ethiopia Guji"),  # the same coffee, sold to cafes
    ])  # fmt: skip
    con = build(lake, tmp_path, select=RELEASE_SEL, tests=False)
    wholesale = dict(
        con.execute("select split_part(coffee_id, ':', 2), is_wholesale from public_coffee").fetchall()
    )
    assert wholesale == {"OLD": False, "GUJI": False, "WGUJI": True}  # kept, flagged
    assert [r[0] for r in con.execute("select coffee_id from mart_new_arrivals").fetchall()] == [
        f"{rid}:GUJI"
    ]
    assert (
        con.execute("select sum(coffees) from mart_market where origin_country = 'Ethiopia'").fetchone()[0]
        == 1
    )
    assert (
        con.execute("select coffees_listed from dim_roaster where roaster_id = ?", [rid]).fetchone()[0] == 2
    )
    con.close()

    site.build(tmp_path / "coffee.duckdb", tmp_path / "site")
    catalog = json.loads((tmp_path / "site" / "catalog" / "catalog.json").read_text())
    titles = [r[catalog["columns"].index("title")] for r in catalog["rows"]]
    assert "Wholesale - 5LB Ethiopia Guji" not in titles and "Ethiopia Guji" in titles

    # The app's picker and Claude's search read the exported mart; neither offers the wholesale twin by default.
    mart = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    lake.write_mart("dim_coffee", mart, "select * from dim_coffee")
    mart.close()
    shots._catalog_cache.clear()
    retail = sorted(t for _, _, t, is_retail, _ in shots._catalog(lake) if is_retail)
    assert retail == ["Colombia Supremo", "Ethiopia Guji"]
    # Matching still sees the twin, so a bag that says wholesale gets the wholesale coffee_id (review #3). Any
    # other bag is decided among retail coffees: the twin ties with its retail coffee, and mustn't make it unclear.
    assert shots.match_bag(None, "Wholesale - 5LB Ethiopia Guji", lake)[0] == f"{rid}:WGUJI"
    coffee_id, offered = shots.match_bag(None, "Ethiopia Guji", lake)
    assert coffee_id == f"{rid}:GUJI" and f"{rid}:WGUJI" not in {m["coffee_id"] for m in offered}
    assert shots.match_coffee("Onyx Ethiopia Guji", lake)[0] == f"{rid}:GUJI"
    monkeypatch.setenv("COFFEEDATA_LAKE", str(lake.root))
    search = getattr(mcp_server.search_coffees, "fn", mcp_server.search_coffees)
    assert sorted(r["title"] for r in search()["coffees"]) == ["Colombia Supremo", "Ethiopia Guji"]
    assert {r["title"]: r["is_wholesale"] for r in search(include_wholesale=True)["coffees"]} == {
        "Colombia Supremo": False,
        "Ethiopia Guji": False,
        "Wholesale - 5LB Ethiopia Guji": True,
    }


def test_wholesale_twins_count_in_no_weekly_or_roaster_number(lake, tmp_path):
    # Review #2 and #5: the week's price changes and removals, and the archived count, leave wholesale out too
    # A product reclassified as not coffee leaves dim_coffee and, with it, fct_price_event (its events would read
    # as a removal it never had), so it counts in neither number.
    from coffeedata import site

    rid = "onyxcoffeelab.com"
    tagged = lambda pid, tags, **kw: product(pid, **kw) | {"tags": tags}  # noqa: E731
    run(lake, "2026-10-19", rid, [
        product("GUJI", title="Ethiopia Guji"),
        product("WGUJI", title="Wholesale - 5LB Ethiopia Guji"),
        product("WKEN", title="Wholesale - 5LB Kenya Kiambu"),
        product("GONE"),
        product("LEFT", title="Kenya Nyeri"),
    ])  # fmt: skip
    run(lake, "2026-10-26", rid, [  # LEFT and WKEN are gone
        product("GONE", coffee=False),  # no longer coffee: out of dim_coffee and fct_price_event, not a removal
        product("GUJI", price=22.0, title="Ethiopia Guji"),
        product("WGUJI", price=99.0, title="Wholesale - 5LB Ethiopia Guji"),  # repriced
        tagged("OLD", ["Archived"], available=False, title="Colombia Supremo"),
        tagged("WOLD", ["Archived"], available=False, title="Wholesale - 5LB Colombia Supremo"),
    ])  # fmt: skip
    con = build(lake, tmp_path, select=RELEASE_SEL, tests=False)
    [archived] = con.execute(
        "select coffees_archived from dim_roaster where roaster_id = ?", [rid]
    ).fetchone()
    assert archived == 1  # OLD; its wholesale twin WOLD isn't counted
    con.close()
    site.build(tmp_path / "coffee.duckdb", tmp_path / "site")
    landing = " ".join((tmp_path / "site" / "index.html").read_text().split())
    assert "<b>1</b> price changes · <b>1</b> delisted" in landing


@for_models("+dim_coffee", "+int_fetch_product_inputs", "+int_fetch_coffees")
def test_tags_are_decoded_in_the_build_and_kept_raw_in_the_lake(lake, tmp_path, dbt_select):
    """Some stores' APIs escape tags (WooCommerce term names: "Parts &amp; Equipment"). The build decodes them,
    so the classifier reads the tag the store shows; the lake keeps the raw value, and the product-version key
    (input_hash) stays over it, so stored verdicts and enrichments still join."""
    from coffeedata import products

    rid = "onyxcoffeelab.com"
    probe(lake, "2026-10-18", rid)
    mug = product("M", title="Logo Mug", coffee=False) | {"tags": ["Parts &amp; Equipment"]}
    bean = product("K", title="Kenya Kamwangi AA Washed") | {"tags": ["Coffee &gt; Single Origin", "Kenya"]}
    run(lake, "2026-10-19", rid, [mug, bean], coffees=None)
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    tags = dict(con.execute("select product_id, tags from int_snapshots").fetchall())
    assert tags == {"M": ["Parts & Equipment"], "K": ["Coffee > Single Origin", "Kenya"]}
    assert con.execute("select product_id from dim_coffee").fetchall() == [("K",)]
    assert con.execute("select tags from int_fetch_product_inputs order by product_id").fetchall() == [
        (["Coffee > Single Origin", "Kenya"],),
        (["Parts & Equipment"],),
    ]
    assert con.execute("select coffees from int_fetch_coffees").fetchall() == [(1,)]
    keys = dict(con.execute("select product_id, input_hash from int_snapshots").fetchall())
    con.close()
    raw = duckdb.connect().execute(
        f"select product_id, tags, {products.input_hash_sql('s')} from read_parquet('{lake.root}/snapshots/*/*.parquet') s"
    )
    got = {pid: (t, h) for pid, t, h in raw.fetchall()}
    assert got == {
        "M": (["Parts &amp; Equipment"], keys["M"]),
        "K": (["Coffee &gt; Single Origin", "Kenya"], keys["K"]),
    }


@for_models("+dim_coffee", "+int_fetch_coffees")
def test_a_gear_tag_that_shows_once_decoded_is_gear_to_every_reader(lake, tmp_path, dbt_select):
    """The build reads decoded tags, and the crawl, the enrichment job and the verdict job the lake's raw ones. "Parts&nbsp;"
    is a gear tag only once decoded, so the rules decode what they are given (products.item): P is no coffee to any of
    them, and no filter of the owner's on a tag misses it for its escapes."""
    from coffeedata import classify, enrich, verdict

    rid = "onyxcoffeelab.com"
    probe(lake, "2026-10-18", rid)
    part = product("P", title="Coffee P Roast") | {"tags": ["Parts&nbsp;"]}
    gift = product("G", title="Coffee G Roast") | {"tags": ["Gifts &amp; Sets"]}
    bean = product("K", title="Kenya Kamwangi AA Washed") | {"tags": ["Coffee &gt; Single Origin"]}
    run(lake, "2026-10-19", rid, [part, gift, bean], coffees=None)
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    assert con.execute("select product_id from dim_coffee order by 1").fetchall() == [("G",), ("K",)]
    assert con.execute("select coffees from int_fetch_coffees").fetchall() == [(2,)]
    keys = dict(con.execute("select product_id, input_hash from int_snapshots").fetchall())
    con.close()
    with lake.connect() as crawl:
        crawl.execute("create temp table int_last_ok_fetch as select ? as roaster_id, batch_id, null::int as coffees, "
                      f"3 as products from {lake.scan('snapshots')} limit 1", [rid])  # fmt: skip
        crawl.execute(f"create temp table int_fetch_coffees ({registry.FETCH_COFFEES})")
        registry.count_last_ok(lake, crawl)
        assert crawl.execute("select coffees from int_fetch_coffees").fetchall() == [(2,)]
    assert {c["product_id"] for c in enrich.candidates(lake)} <= {"G", "K"}
    asked = {r["input_hash"]: r for r in verdict.pending(lake, "m", 10, ())}
    assert asked.keys() == {keys["G"], keys["K"]}  # the version's key is over the raw tags still
    sets = (classify.KeywordFilter("gifts & sets", "tags"),)
    assert [r["input_hash"] for r in verdict.pending(lake, "m", 10, sets)] == [keys["K"]]
    # what Claude is shown is the listing as the store sent it, as every stored verdict was asked
    assert "Tags: Gifts &amp; Sets\n" in verdict.listing(verdict.item(asked[keys["G"]]))


# Each error-severity guard that no input can trip through the models (its model's own filter already keeps such rows
# out), with the bad row the guard exists to stop, written into the built table it reads.
GUARD_BREAKS = {
    "value_between_dim_coffee_price_per_100g__100_0__0_5": "update dim_coffee set price_per_100g = 250 where product_id = 'A'",
    "sane_coffee_listings": "update dim_coffee set title = 'Replacement Burrs' where product_id = 'A'",
    "unique_key_int_runs_roaster_id__run_date": "insert into int_runs select * from int_runs limit 1",
    "public_tables_are_facts_only": "alter table public_coffee add column tags varchar[]",
    # a latest version with no bag-weight row (#136): dim_coffee would silently keep its stored grams
    "variant_grams_are_valid": "delete from int_variant_grams",
    # a published roaster that is a chain: public_roaster would have stopped leaving chains out
    "public_tables_have_no_chain": "update dim_roaster set is_chain = true where roaster_id = 'onyxcoffeelab.com'",
    # a published value only OpenStreetMap gave (#90; the lake below has an osm record of Onyx in Bentonville):
    # int_registry would have let it through
    "public_values_have_open_provenance": "update public_roaster set city = 'Bentonville' "
    "where roaster_id = 'onyxcoffeelab.com'",
    # a published state that is no USPS code (Overture's ISO 3166-2 form): int_registry's usps_state would have
    # stopped normalizing it
    "relationships_public_roaster_state__code__ref_usps_states_": "update public_roaster set state = 'US-AR' where roaster_id = 'onyxcoffeelab.com'",
    # a published city with its state still in it: int_city_tidied would have stopped stripping it
    "public_cities_are_clean": "update public_roaster set city = 'Rogers, AR' where roaster_id = 'onyxcoffeelab.com'",
    # a country that is no ISO 3166-1 alpha-2 code
    "relationships_dim_roaster_country__alpha2__ref_iso_3166_1_": "update dim_roaster set country = 'USA' where roaster_id = 'onyxcoffeelab.com'",
}


# A guard that reads steps of its own reads tables: they are built again over the bad row, as a build would.
GUARD_STEPS = {
    "public_values_have_open_provenance": "ops_coffee_roasters ops_published_values ops_published_roasters",
}


def test_each_pass_path_guard_fails_on_the_row_it_guards_against(lake, tmp_path):
    """The bounds on dim_coffee.price_per_100g, sane_coffee_listings, int_runs' key, public_tables_are_facts_only,
    variant_grams_are_valid, public_tables_have_no_chain, public_values_have_open_provenance, the references of
    public_roaster.state and dim_roaster.country, and public_cities_are_clean pass on every synthetic build, since the models never produce such a row. Each is made to fail here, so a guard that stopped
    selecting anything (a renamed column, a dropped ref) would show."""
    rid = "onyxcoffeelab.com"
    probe(lake, "2026-10-18", rid)
    run(lake, "2026-10-19", rid, [product("A"), product("B", 18.0)])
    # An OpenStreetMap record of Onyx (curated in the seed, so it publishes the seed's city, Rogers): the value
    # public_values_have_open_provenance's break plants is one OpenStreetMap did give.
    lake.write("registry", "registry/source=osm/x.parquet", [
        {"added_at": datetime(2026, 10, 1, tzinfo=UTC), "source": "osm", "roaster_id": rid, "name": "Onyx",
         "city": "Bentonville", "state": "AR", "locations": 1},
    ])  # fmt: skip
    build(lake, tmp_path, tests=False).close()
    db = tmp_path / "coffee.duckdb"
    clean = tmp_path / "clean.duckdb"
    shutil.copy(db, clean)
    ok = run_dbt(lake, tmp_path, "test", "--select", " ".join(GUARD_BREAKS))
    assert ok.returncode == 0, ok.stdout[-2000:]
    assert_guards_passed(tmp_path / "target", set(GUARD_BREAKS))
    for guard, break_it in GUARD_BREAKS.items():
        with duckdb.connect(str(db)) as con:
            con.execute(break_it)
        if guard in GUARD_STEPS:
            steps = run_dbt(lake, tmp_path, "run", "--select", GUARD_STEPS[guard])
            assert steps.returncode == 0, (guard, steps.stdout[-2000:])
        bad = run_dbt(lake, tmp_path, "test", "--select", guard)
        assert bad.returncode != 0 and "ERROR=1 " in bad.stdout, (guard, bad.stdout[-2000:])
        shutil.copy(clean, db)


def test_locations_are_cleaned_once_before_they_are_served(lake, tmp_path):
    """int_registry writes a US roaster's state as its USPS code and tidies its city (int_city_tidied) before
    anything reads them: Overture's US-NC is NC, as the seed writes it; "DURHAM, NC" is Durham; "Saint Louis" in
    Missouri is the Census Gazetteer's St. Louis. The picks stay in int_registry as state_raw and city_raw, and the
    published values still pass public_values_have_open_provenance (a format of the open value, not another)."""
    at = datetime(2026, 10, 20, tzinfo=UTC)
    lake.write("registry", "registry/source=overture/x.parquet", [
        {"added_at": at, "source": "overture", "roaster_id": "counterculturecoffee.com", "name": "Counter Culture Coffee",
         "city": "DURHAM, NC", "state": "US-NC", "locations": 1},
        {"added_at": at, "source": "overture", "roaster_id": "stl.example", "name": "STL Roasters",
         "city": " Saint  Louis ", "state": "US-MO", "locations": 1},
    ])  # fmt: skip
    for rid in ("counterculturecoffee.com", "stl.example", "onyxcoffeelab.com"):
        probe(lake, "2026-10-18", rid)
        run(lake, "2026-10-19", rid, [product("A")])
    build(
        lake,
        tmp_path,
        select=("+public_roaster", "+public_coffee", "+public_values_have_open_provenance"),
        tests=False,
    ).close()
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    got = con.execute("select roaster_id, city, state from public_roaster order by 1").fetchall()
    raw = con.execute("select roaster_id, city_raw, state_raw, city_match from int_registry "
                      "where roaster_id in ('counterculturecoffee.com', 'stl.example') order by 1").fetchall()  # fmt: skip
    coffee = con.execute("select distinct roaster_id, roaster_state from public_coffee order by 1").fetchall()
    con.close()
    assert got == [("counterculturecoffee.com", "Durham", "NC"), ("onyxcoffeelab.com", "Rogers", "AR"),
                   ("stl.example", "St. Louis", "MO")]  # fmt: skip
    assert raw == [("counterculturecoffee.com", "DURHAM, NC", "US-NC", "exact"),
                   ("stl.example", " Saint  Louis ", "US-MO", "exact")]  # fmt: skip
    assert coffee == [("counterculturecoffee.com", "NC"), ("onyxcoffeelab.com", "AR"), ("stl.example", "MO")]
    for guard in (
        "relationships_public_roaster_state__code__ref_usps_states_",
        "public_cities_are_clean",
        "public_values_have_open_provenance",
    ):
        ok = run_dbt(lake, tmp_path, "test", "--select", guard)
        assert ok.returncode == 0 and "PASS=1 " in ok.stdout, (guard, ok.stdout[-2000:])


# The tests covenant writes for a key: on int_runs (roaster_id, run_date), whose parts each have a not_null beside the
# unique_key, on mart_dial_in, whose grinder_id and key may be null, and on mart_market: what is written into the built
# table, and whether the test must then fail.
RUNS_KEY = "unique_key_int_runs_roaster_id__run_date"
RUNS_KEY_PARTS = ("not_null_int_runs_roaster_id", "not_null_int_runs_run_date")
DIAL_IN_KEY = "unique_key_mart_dial_in_user_id__grinder_id__grain__key__grinder_id__key"
_DIAL_IN = (
    "insert into mart_dial_in (user_id, grinder_id, grain, key) values ({user}, {grinder}, 'coffee', 'k')"
)
GRAIN_CASES = [
    (RUNS_KEY, "insert into int_runs select * from int_runs limit 1", True),
    # A null key part. `unique` over roaster_id || '|' || run_date, which unique_key replaced, passed this row.
    *((test, f"insert into int_runs select * replace (null as {test.removeprefix('not_null_int_runs_')}) "
             "from int_runs limit 1", True) for test in RUNS_KEY_PARTS),
    # A column listed as nullable may be null, once per key: two rows sharing the null are a duplicate.
    (DIAL_IN_KEY, _DIAL_IN.format(user="'u'", grinder="null"), False),
    (DIAL_IN_KEY, ";".join([_DIAL_IN.format(user="'u'", grinder="null")] * 2), True),
    (DIAL_IN_KEY, _DIAL_IN.format(user="null", grinder="'g'"), True),  # user_id isn't nullable
    # Each column is compared on its own: ('a|b', 'c') and ('a', 'b|c') are two keys, not one.
    ("unique_key_mart_market_origin_country__process",
     "insert into mart_market (origin_country, process) values ('a|b', 'c'), ('a', 'b|c')", False),
]  # fmt: skip


def _shot(lake, shot_id: str, **fields) -> None:
    lake.write("shots", f"shots/{shot_id}__20261020T060000.parquet", [{
        "shot_id": shot_id, "logged_at": at("2026-10-20", 6), "deleted": False, "brewed_at": at("2026-10-20", 7),
        "grinder_setting": 10.0, "dose_g": 18.0, "yield_g": 36.0, "time_s": 28.0, "brew_method": "espresso",
        "rating": 4, "is_milk_drink": False} | fields])  # fmt: skip


def test_the_grain_test_fails_on_a_duplicate_key_and_on_a_null_key_part(lake, tmp_path):
    rid = "onyxcoffeelab.com"
    run(lake, "2026-10-19", rid, [product("A")])
    # Two shots that name neither a coffee nor a bag (Shot allows it): one mart_dial_in row whose key is null. The
    # build's gate passes it (key is nullable); without that, one such private shot would hold back the release.
    _shot(lake, "s1")
    _shot(lake, "s2", rating=5)
    _shot(lake, "s3", coffee_freetext="House Espresso")
    con = build(lake, tmp_path, select=("+int_runs", "+mart_dial_in", "+mart_market"), tests=False)
    assert con.execute("select key, shots from mart_dial_in where grain = 'coffee' order by key nulls first").fetchall() == [
        (None, 2), ("freetext:house espresso", 1)]  # fmt: skip
    con.close()
    db = tmp_path / "coffee.duckdb"
    clean = tmp_path / "clean.duckdb"
    shutil.copy(db, clean)
    for test in dict.fromkeys(t for t, *_ in GRAIN_CASES):  # each passes on the clean build
        ok = run_dbt(lake, tmp_path, "test", "--select", test)
        assert ok.returncode == 0 and "PASS=1 " in ok.stdout, (test, ok.stdout[-2000:])
    for test, write, fails in GRAIN_CASES:
        with duckdb.connect(str(db)) as con:
            for statement in write.split(";"):
                con.execute(statement)
        r = run_dbt(lake, tmp_path, "test", "--select", test)
        assert (r.returncode != 0 and "ERROR=1 " in r.stdout) == fails, (test, write, r.stdout[-2000:])
        assert fails or "PASS=1 " in r.stdout, (test, write, r.stdout[-2000:])
        shutil.copy(clean, db)


def _manifest_nodes(lake, tmp_path, name: str, **extra_vars) -> dict:
    """dbt parse's manifest nodes, with these vars on top of run_dbt's."""
    r = run_dbt(lake, tmp_path / name, "parse", **extra_vars)
    assert r.returncode == 0, r.stdout[-2000:]
    return json.loads((tmp_path / name / "target" / "manifest.json").read_text())["nodes"]


def test_gate_tests_depend_on_their_models_whatever_the_vars(lake, tmp_path):
    """A gate test that reads its model only when a build var is set still declares it (-- depends_on), so dbt's
    graph (lineage, --select model+, the build order) is the same with and without the build's vars. Every gate
    test has a model."""

    def parents(name, **extra_vars) -> dict[str, list[str]]:
        nodes = _manifest_nodes(lake, tmp_path, name, **extra_vars)
        return {
            n["name"]: sorted(n["depends_on"]["nodes"])
            for n in nodes.values()
            if n["resource_type"] == "test"
        }

    plain = parents("plain")
    assert [t for t, p in plain.items() if not p] == []
    assert plain["run_ok_rate"] == ["model.coffeedata.run_completeness"]
    assert plain["build_metrics_in_band"] == [
        "model.coffeedata.int_build_marks",
        "model.coffeedata.int_metric_bands",
        "model.coffeedata.mart_build_profile",
    ]
    built = parents("vars", as_of_run="2026-10-19", today="2026-10-20", build_id="20261020T060000-abcdef",
                    require_verdicts=True, baseline_build="20261013T060000-abcdef")  # fmt: skip
    assert built == plain


def _tests_a_whole_key(test: dict) -> bool:
    """A key of a contract that only warns is an odcs_check. A table of one row has no key: its contract holds it to
    exactly one."""
    return test["test_metadata"]["name"] == "unique_key" or test["config"]["meta"].get("rule") in (
        "unique_key",
        "one_row",
    )


def test_every_model_has_a_description_and_a_grain_test(lake, tmp_path):
    """docs/dbt/CONVENTION.md, sections 5 and 7, held for the next model too: every model of the public project has
    a description and a grain test: `unique_key` on the model, `unique` and `not_null` on one of its columns, or for
    a table of one row the rule that it has exactly one. And no uniqueness test builds its key with || (a null part passes it). The generated base models (models/base/,
    which covenant generates) are the exception: they mirror append-only raw, one row per raw record, so they claim
    no key, and staging, which reads them, carries each table's grain test."""
    nodes = _manifest_nodes(lake, tmp_path, "parse")
    base = {uid for uid, n in nodes.items() if n["resource_type"] == "model" and n["fqn"][1:2] == ["base"]}
    assert len(base) >= 18 and all(nodes[uid]["name"].startswith("base_") for uid in base)
    models = {uid: n["name"] for uid, n in nodes.items() if n["resource_type"] == "model" and uid not in base}
    grain, single, joined = set(), {}, []
    for n in nodes.values():
        test = (n.get("test_metadata") or {}).get("name")
        if n["resource_type"] != "test" or not test:
            continue
        column = n.get("column_name") or (n["test_metadata"].get("kwargs") or {}).get("column_name") or ""
        if test == "unique" and "||" in column:
            joined.append(n["name"])
        if _tests_a_whole_key(n):
            grain.add(n["attached_node"])
        elif test in ("unique", "not_null") and re.fullmatch(r"\w+", column):
            single.setdefault((n["attached_node"], column), set()).add(test)
    grain |= {uid for (uid, _), tests in single.items() if tests == {"unique", "not_null"}}
    assert len(models) >= 43
    assert sorted(m for uid, m in models.items() if not nodes[uid]["description"].strip()) == [], (
        "no description"
    )
    assert sorted(m for uid, m in models.items() if uid not in grain) == [], "no grain test"
    assert joined == [], "a key built with ||: use unique_key (docs/dbt/CONVENTION.md, section 5)"


def _build_with_a_chain(lake, tmp_path):
    """onyxcoffeelab.com and intelligentsia.com each list one Kenya; the seed gives intelligentsia.com 21 stores,
    one over chain_store_threshold, so it is a chain."""
    import csv

    config = tmp_path / "config"
    config.mkdir()
    with (FIX / "roasters.csv").open() as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["locations"] = "21" if r["roaster_id"] == "intelligentsia.com" else r["locations"]
    with (config / "roasters.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    for rid, title in (("onyxcoffeelab.com", "Kenya Kiambu"), ("intelligentsia.com", "Kenya Gichathaini")):
        probe(lake, "2026-10-18", rid)
        run(lake, "2026-10-19", rid, [product("A", title=title)])
    return build(lake, tmp_path, config_dir=str(config), build_id="20261020T060000-abcdef", as_of_run="2026-10-19",
                 select=RELEASE_SEL, tests=False, **ANY_RUN)  # fmt: skip


def test_a_chains_coffees_leave_the_market_and_the_site_catalog(lake, tmp_path):
    """is_chain (more than 20 stores): mart_market and everything on the site (the catalog, the headline counts, the
    charts and the states) leave a chain's coffees out."""
    from coffeedata import site

    con = _build_with_a_chain(lake, tmp_path)
    assert dict(con.execute("select roaster_id, is_chain from dim_coffee").fetchall()) == {
        "onyxcoffeelab.com": False, "intelligentsia.com": True}  # fmt: skip
    assert con.execute(
        "select coffees, roasters from mart_market where origin_country = 'Kenya'"
    ).fetchall() == [(1, 1)]
    con.close()
    out = tmp_path / "site"
    site.build(tmp_path / "coffee.duckdb", out)
    catalog = json.loads((out / "catalog" / "catalog.json").read_text())
    assert {r[catalog["columns"].index("coffee_id")].split(":")[0] for r in catalog["rows"]} == {
        "onyxcoffeelab.com"
    }
    assert not site.INCLUDE_CHAINS
    landing = (out / "index.html").read_text()
    for n, label in ((1, "coffees listed"), (1, "roasters with coffee listed"), (1, "origin countries")):
        assert f'<div class="n">{n}</div><div class="l">{label}</div>' in landing
    assert "Kenya: 1 coffees in stock" in landing and "Gichathaini" not in landing
    # The process chart: the chain's in-stock Kenya isn't counted either.
    # Once in each of the chart's two drawings (wide and narrow).
    assert re.findall(r": (\d+) coffees in stock", (out / "catalog" / "index.html").read_text()) == ["1", "1"]


def test_every_chain_override_names_a_registry_roaster():
    """An override for a roaster_id the registry doesn't list would decide nothing, silently: each one of
    config/seeds/chain_overrides.csv names a roaster of config/roasters.csv, with a reason."""
    import csv

    with (ROOT / "config" / "roasters.csv").open(newline="") as f:
        registry = {r["roaster_id"] for r in csv.DictReader(f)}
    with (ROOT / "config" / "seeds" / "chain_overrides.csv").open(newline="") as f:
        overrides = list(csv.DictReader(f))
    assert overrides and all(o["roaster_id"] in registry for o in overrides), [
        o["roaster_id"] for o in overrides if o["roaster_id"] not in registry
    ]
    assert all(o["is_chain"] in ("true", "false") and len(o["reason"]) >= 3 for o in overrides)


def test_public_market_weekly_leaves_out_chains(lake, tmp_path):
    """Formerly a strict xfail (docs/RULES.md rule 77): public_market_weekly counted a chain's coffees that
    mart_market and the site left out. public_roaster now leaves chains out, so the Kenya cell is onyx's alone."""
    con = _build_with_a_chain(lake, tmp_path)
    got = con.execute(
        "select coffees, roasters from public_market_weekly where origin_country = 'Kenya'"
    ).fetchall()
    con.close()
    assert got == [(1, 1)]


def test_a_chain_is_crawled_and_kept_internally_but_never_public(lake, tmp_path):
    """The owner's decision: chains are still scraped, but filtered from the public result. The chain's coffee and
    price events stay in dim_coffee and fct_price_event; no public table, and not the site, has its rows."""
    from coffeedata import public, site

    con = _build_with_a_chain(lake, tmp_path)
    chain, indie = "intelligentsia.com", "onyxcoffeelab.com"
    row = con.execute(
        "select is_chain, coffees_listed from dim_roaster where roaster_id = ?", [chain]
    ).fetchone()
    assert row == (True, 1)
    assert con.execute("select count(*) from fct_price_event where roaster_id = ?", [chain]).fetchone()[0] > 0
    # public_market_weekly has no roaster_id: test_public_market_weekly_leaves_out_chains covers it
    assert set(public.PUBLIC_TABLES) - {"public_market_weekly"} == {
        "public_roaster",
        "public_coffee",
        "public_price_event",
    }
    sql = "select count(*) filter (where roaster_id = ?), count(*) filter (where roaster_id = ?) from {}"
    for table in ("public_roaster", "public_coffee", "public_price_event"):
        chains, indies = con.execute(sql.format(table), [chain, indie]).fetchone()
        assert chains == 0 and indies > 0, table
    con.close()
    ok = run_dbt(lake, tmp_path, "test", "--select", "public_tables_have_no_chain")
    assert ok.returncode == 0 and "PASS=1 " in ok.stdout, ok.stdout[-2000:]
    out = tmp_path / "site"
    site.build(tmp_path / "coffee.duckdb", out)
    assert chain not in (out / "catalog" / "catalog.json").read_text()


# --- Suspected bugs (docs/RULES.md): what the models should output. Strict xfails: each fails once fixed. ---------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="suspected bugs: the dbt unit tests tagged suspected_bug fail today (flavor_lookup_ignores_case: a "
    "capitalised note gets no category; a_bag_with_no_shots_has_none_in_window: null, not 0)",
)
@pytest.mark.parametrize(
    "unit_test", ["flavor_lookup_ignores_case", "a_bag_with_no_shots_has_none_in_window"]
)
def test_suspected_bug_unit_tests(lake, tmp_path, unit_test):
    run(lake, "2026-10-19", "onyxcoffeelab.com", [product("A")])
    build(lake, tmp_path, tests=False).close()  # dbt reads the inputs' column types from built tables
    r = run_dbt(lake, tmp_path, "test", "--select", unit_test)
    # Only the expected failure is an xfail; anything else raises RuntimeError, which fails the test:
    # - the named unit test must have been selected and run (renamed, deleted or disabled, dbt runs nothing and
    #   exits 0, and the bug would go untracked);
    # - a failure must be its output differing from the expected one, not a broken test.
    if "TOTAL=1" not in r.stdout or f"::{unit_test}" not in r.stdout:
        raise RuntimeError(f"{unit_test} wasn't selected and run:\n{r.stdout[-2000:]}")
    if r.returncode and "differs from" not in r.stdout:
        raise RuntimeError(r.stdout[-2000:])
    assert r.returncode == 0 and "PASS=1 " in r.stdout, r.stdout[-2000:]


@for_models("+stg_enrichments")
def test_the_enrichment_tie_break_is_the_same_in_every_time_zone(lake, tmp_path, dbt_select):
    """Two extractions stored in the same second: stg_enrichments, a view, picks the same one whatever the reader's time
    zone. It once picked by a hash of the row's text, which holds extracted_at in the session's zone."""
    rid = "onyxcoffeelab.com"
    pids = [f"P{i}" for i in range(8)]
    run(lake, "2026-10-19", rid, [product(p) for p in pids])
    lake.write_partition("enrichments", "2026-10-19", "llm1", [
        {"extracted_at": at("2026-10-19"), "roaster_id": rid, "product_id": p, "body_hash": f"b{p}", "method": "llm",
         "needs_llm": False, "origin_country": country, "process": "washed"}
        for p in pids for country in ("Ethiopia", "Kenya")])  # fmt: skip
    build(lake, tmp_path, select=dbt_select, tests=False).close()
    picks = {}
    for tz in ("UTC", "Asia/Tokyo"):
        with duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True) as con:
            con.execute(f"set TimeZone = '{tz}'")
            picks[tz] = con.execute(
                "select product_id, origin_country from stg_enrichments order by 1"
            ).fetchall()
    assert len(picks["UTC"]) == len(pids)
    assert picks["UTC"] == picks["Asia/Tokyo"]


@for_models("+dim_coffee")
def test_bag_weights_are_read_again_from_the_stored_text(lake, tmp_path, dbt_select):
    """int_variant_grams (coffeedata.bag_weight) gives dim_coffee its grams: a weight in the product title, a
    slug-style option or the description fills options the crawler stored none for; a misread option ("1/2 lb" stored
    as 907 g) is corrected; a pack with a count is its total; a bundle's weight is dropped and not refilled from the
    title; a stored weight the listing never states (Shopify's grams) is dropped. The raw snapshots keep what the
    crawler stored."""
    rid = "onyxcoffeelab.com"
    probe(lake, "2026-10-18", rid)

    def opts(p, *variants):
        p["variants"] = [
            {
                "variant_id": f"{p['product_id']}-{i}",
                "title": t,
                "price_usd": price,
                "grams": g,
                "available": True,
            }
            for i, (t, price, g) in enumerate(variants)
        ]
        return p

    products = [
        opts(product("A", title="Bolivia Coffee - 1 lb"), ("Whole Bean", 20.0, None), ("Drip", 20.0, None)),
        opts(
            product("B", title="Colombia Coffee"),
            ("1-lb-whole-bean", 18.0, None),
            ("5-lb-whole-bean", 80.0, None),
        ),
        opts(product("C", title="Mexico Coffee"), ("1/2 lb", 10.0, 907), ("1 lb", 18.0, 454)),
        opts(product("D", title="Kenya Coffee"), ("Whole Bean", 17.0, None)),
        opts(product("E", title="Peru Coffee"), ("12oz - 3 Pack", 45.0, 340)),
        opts(product("F", title="Sumatra Coffee 12 oz"), ("12 oz Bundle", 30.0, 340)),
        opts(product("G", title="Ethiopia Coffee"), ("Default Title", 19.0, 363)),
    ]
    run(lake, "2026-10-19", rid, products)
    lake.write_partition(
        "bodies",
        "2026-10-19",
        "b1",
        [
            {
                "body_hash": "bD",
                "body_text": "Bright and juicy.\n12 oz bag",
                "first_seen_run": date(2026, 10, 19),
            }
        ],
    )
    con = build(lake, tmp_path, select=dbt_select, tests=False)
    got = dict(
        (
            (pid, (p100, sizes))
            for pid, p100, sizes in con.execute(
                "select product_id, price_per_100g, bag_sizes_g from dim_coffee order by product_id"
            ).fetchall()
        )
    )
    assert got == {
        "A": (4.41, [454]),
        "B": (3.53, [454, 2268]),
        "C": (3.96, [227, 454]),
        "D": (5.0, [340]),
        "E": (4.41, [1021]),
        "F": (None, None),
        "G": (None, None),
    }
    raw = dict(con.execute("select product_id, [v.grams for v in variants] from int_snapshots").fetchall())
    assert raw["A"] == [None, None] and raw["C"] == [907, 454] and raw["E"] == [340]


def test_landing_signup_follows_registration_mode(monkeypatch):
    from coffeedata import site

    monkeypatch.setenv("APP_URL", "https://app.example.org/")
    monkeypatch.delenv("OPEN_SIGNUP", raising=False)
    assert site.legal_updated() == "November 19, 2026"
    assert "Request a beta invite" in _landing()
    monkeypatch.setenv("OPEN_SIGNUP", "1")
    assert site.legal_updated() == "December 18, 2026"
    html = _landing()
    assert 'href="https://app.example.org/join?start=1">Create account' in html
    assert "Invite-only beta" not in html
