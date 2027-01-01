"""The data-quality rules evaluated in eval/dq (README): per-adapter volume bands (#11), near-duplicate roasters
(#12), price per 100 g outliers (#7) and cross-table reconciliation (#4). Each warns and never fails the build."""

import argparse
import re
import subprocess
from pathlib import Path

import duckdb
import pytest

from .lakehelp import ANY_SHARE, at, builds_with, for_models, manifest, needs_dbt, run, served_now
from .lakehelp import product as _product
from .test_dbt import build, run_dbt
from .test_quality import _passing_builds


def product(*args, **kwargs) -> dict:
    """lakehelp.product, priced in stated USD: these stores aren't in the fixture registry, so a price with no
    currency wouldn't count as dollars (int_snapshots, is_usd)."""
    p = _product(*args, **kwargs)
    p["variants"] = [v | {"currency": "USD"} for v in p["variants"]]
    return p


pytestmark = needs_dbt
WEEK1, WEEK2 = "2026-10-19", "2026-10-26"


def _metrics(con, prefix: str) -> dict[str, float]:
    rows = con.execute(
        "select metric, value from mart_build_profile where metric like ?", [prefix]
    ).fetchall()
    return dict(rows)


def _priced(pid: str, price: float | None) -> dict:
    return product(pid, price, title=f"Kenya {pid} Washed Light Roast")


def _test(lake, tmp_path, name: str, **dbt_vars):
    return run_dbt(lake, tmp_path, "test", "--select", name, **dbt_vars)


def _break(tmp_path, *statements: str) -> None:
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"))
    for s in statements:
        con.execute(s)
    con.close()


@for_models("+mart_build_profile")
def test_the_profile_has_the_per_adapter_volume_metrics(lake, tmp_path, dbt_select):
    """adapter_attempted_ok_share counts only the roasters the run tried; the same-store ratios compare each
    roaster's products, and priced products, with its previous fetch that brought products."""
    run(lake, WEEK1, "w.com", [_priced(str(i), 20.0) for i in range(4)], adapter="woocommerce")
    run(lake, WEEK1, "s.com", [_priced(f"s{i}", 20.0) for i in range(2)])
    run(lake, WEEK1, "t.com", [_priced(f"t{i}", 20.0) for i in range(2)])
    # This week: w.com's fetch "succeeds" with two prices gone (a price wipe), s.com fails, t.com isn't tried.
    run(lake, WEEK2, "w.com", [_priced("0", 20.0), _priced("1", 20.0), _priced("2", None), _priced("3", None)],
        adapter="woocommerce")  # fmt: skip
    run(lake, WEEK2, "s.com", None)
    manifest(lake, WEEK2, ["w.com", "s.com", "t.com"])
    # The run is incomplete and mostly failed, so the floors are off: only the metrics are checked.
    floors = {"min_attempted_share": 0, "min_ok_share": 0, "min_adapter_ok_share": 0}
    con = build(lake, tmp_path, select=dbt_select, tests=False, as_of_run=WEEK2, **floors)
    assert _metrics(con, "adapter_attempted_ok_share:%") == {
        "adapter_attempted_ok_share:shopify": 0.0,  # s.com tried and failed; t.com not tried, so not counted
        "adapter_attempted_ok_share:woocommerce": 1.0,
    }
    assert _metrics(con, "adapter_ok_share:%")["adapter_ok_share:shopify"] == 0.0
    assert _metrics(con, "adapter_same_store_%") == {
        "adapter_same_store_products:woocommerce": 1.0,
        "adapter_same_store_priced:woocommerce": 0.5,
    }
    con.close()


def test_a_platforms_price_wipe_warns_against_its_own_history(lake, tmp_path):
    run(lake, WEEK1, "w.com", [_priced(str(i), 20.0) for i in range(4)], adapter="woocommerce")
    run(lake, WEEK2, "w.com", [_priced("0", 20.0), _priced("1", 20.0), _priced("2", None), _priced("3", None)],
        adapter="woocommerce")  # fmt: skip
    manifest(lake, WEEK2, ["w.com"])
    flat = {"adapter_attempted_ok_share:woocommerce": 1.0, "adapter_same_store_products:woocommerce": 1.0,
            "adapter_same_store_priced:woocommerce": 1.0}  # fmt: skip
    floors = {"as_of_run": WEEK2, "volume_tolerance": 1e9, "min_adapter_roasters": 1}
    _passing_builds(lake, [flat] * 5, first="2026-08-31")
    r = build(
        lake, tmp_path, check=False, select="+adapter_volume_in_band", **floors
    )  # 5 builds of history: not banded yet
    assert r.returncode == 0 and re.search(r"PASS adapter_volume_in_band", r.stdout), r.stdout[-3000:]
    _passing_builds(lake, [flat], first="2026-10-05")
    r = build(
        lake, tmp_path, check=False, select="+adapter_volume_in_band", **floors
    )  # 6: priced 0.5 is far below 1.0 - 0.10
    assert r.returncode == 0 and re.search(r"WARN 1 adapter_volume_in_band", r.stdout), r.stdout[-3000:]
    # A platform with fewer than min_adapter_roasters roasters with a catalog is never judged.
    r = build(
        lake, tmp_path, check=False, select="+adapter_volume_in_band", **floors | {"min_adapter_roasters": 2}
    )
    assert r.returncode == 0 and re.search(r"PASS adapter_volume_in_band", r.stdout), r.stdout[-3000:]


def test_one_catalog_under_two_roaster_ids_warns_and_generic_titles_do_not(lake, tmp_path):
    lot = ["Kenya Gichathaini AA", "Ethiopia Banko Gotiti Natural", "Colombia Edinson Argote SL28", "Decaf"]
    for rid in ("verve.com", "vervecoffeeroasters.com"):
        run(lake, WEEK2, rid, [product(str(i), title=f"{t} Coffee") for i, t in enumerate(lot)])
    # Four roasters that share only generic titles: each is listed by 4 roasters, so none is rare.
    generic = ["House Blend Coffee", "Espresso Blend Coffee", "French Roast Coffee"]
    for rid in ("a.com", "b.com", "c.com", "d.com"):
        run(lake, WEEK2, rid, [product(f"{rid}{i}", title=t) for i, t in enumerate(generic)])
    r = build(lake, tmp_path, check=False, select="+near_duplicate_roasters")
    assert r.returncode == 0 and re.search(r"WARN 1 near_duplicate_roasters", r.stdout), r.stdout[-3000:]
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    pairs = con.execute(
        "select roaster_a, roaster_b, shared from main_dbt_test__audit.near_duplicate_roasters"
    )
    assert pairs.fetchall() == [("verve.com", "vervecoffeeroasters.com", 4)]
    con.close()


def test_a_price_per_100g_far_from_its_peers_warns(lake, tmp_path):
    peers = [product(str(i), 14.0 + i * 0.5, title=f"Guatemala Lot {i} Washed Coffee") for i in range(10)]
    pesos = product(
        "mx", 190.0, title="Mexico Chiapas Bourbon Coffee"
    )  # 190 pesos read as dollars: $55.88 per 100 g
    half_pound = product("hp", 6.0, title="Guatemala Huehuetenango Coffee")  # $6 for "1/2 lb" read as 907 g
    half_pound["variants"][0] |= {"title": "1/2 lb", "grams": 907}
    run(lake, WEEK2, "r.com", [*peers, pesos, half_pound])
    r = build(lake, tmp_path, check=False, select="+price_per_100g_outliers")
    assert r.returncode == 0 and re.search(r"WARN 2 price_per_100g_outliers", r.stdout), r.stdout[-3000:]
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    rows = con.execute("select coffee_id, z > 0 from main_dbt_test__audit.price_per_100g_outliers order by 1")
    assert rows.fetchall() == [("r.com:hp", False), ("r.com:mx", True)]
    con.close()


def test_the_public_tables_reconcile_and_a_reclassified_product_is_no_disagreement(lake, tmp_path):
    """The 2026-11-02 case: products reclassified as not coffee leave dim_coffee. They used to keep their events (24
    orphan events in that release, 1,313 by 2026-11-16, each read as a false `removed`), and fct_price_event's
    relationships test only warned. Now fct_price_event keeps only coffees in dim_coffee, by dim_coffee's own
    latest-version rule: the reclassified product has no events at all, the relationships test is an error and
    passes, and the reconciliation still passes."""
    run(lake, WEEK1, "onyxcoffeelab.com", [product("A"), product("P", title="French Roast Single Cups")])
    run(lake, WEEK2, "onyxcoffeelab.com", [product("A"), product("P", coffee=False, title="Mug P")])
    manifest(lake, WEEK2, ["onyxcoffeelab.com"])
    reconcile_sel = (
        "+public_tables_reconcile",
        "+relationships_fct_price_event_coffee_id__coffee_id__ref_dim_coffee_",
        "+odcs__public_price_event__coffee_id_roaster_id_in_public_coffee",
    )
    r = build(lake, tmp_path, check=False, select=reconcile_sel, as_of_run=WEEK2)
    assert r.returncode == 0 and re.search(r"PASS public_tables_reconcile", r.stdout), r.stdout[-3000:]
    assert re.search(r"PASS relationships_fct_price_event_coffee_id", r.stdout), r.stdout[-3000:]
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    events = dict(
        con.execute(
            "select split_part(coffee_id, ':', 2), count(*) from fct_price_event group by 1"
        ).fetchall()
    )
    in_dim = {r[0] for r in con.execute("select split_part(coffee_id, ':', 2) from dim_coffee").fetchall()}
    con.close()
    assert "P" not in events and "P" not in in_dim  # neither its week-1 `new` nor a false `removed` in week 2
    assert events.get("A", 0) >= 1 and "A" in in_dim
    _break(
        tmp_path,
        "update public_roaster set coffees_listed = coffees_listed + 1",  # roaster_counts
        "update dim_roaster set coffees_listed = coffees_listed + 1",  # listed_total
        "update public_price_event set roaster_id = 'elsewhere.com' where coffee_id like '%:A'",  # event_roaster
        "insert into fct_price_event (coffee_id, roaster_id, event) values ('onyxcoffeelab.com:gone', "
        "'onyxcoffeelab.com', 'new')",  # an orphan event: the relationships test's, not the reconciliation's
    )
    r = _test(lake, tmp_path, "public_tables_reconcile")
    assert r.returncode == 0 and re.search(r"WARN 2 public_tables_reconcile", r.stdout), r.stdout[-3000:]
    # event_roaster, an error of its own
    r = _test(lake, tmp_path, "odcs__public_price_event__coffee_id_roaster_id_in_public_coffee")
    assert r.returncode != 0 and re.search(
        r"FAIL 1 odcs__public_price_event__coffee_id_roaster_id_in_public_coffee", r.stdout
    ), r.stdout[-3000:]
    r = _test(lake, tmp_path, "relationships_fct_price_event_coffee_id__coffee_id__ref_dim_coffee_")
    assert r.returncode != 0 and re.search(r"FAIL 1 relationships_fct_price_event_coffee_id", r.stdout), (
        r.stdout[-3000:]
    )


def _release(tmp_path, name: str, run_date: str = WEEK2, like: str = "", drop=None, change=None) -> Path:
    """The built public tables as the release customers get now, for the next `build` (its `served`), or those of the
    release `like`, another one of this test's. drop: {table: [columns]} left out, as in a release written before
    those columns were added, or {table: None} for one without the table. change: {table: a query over `was`, the
    table's rows}."""
    out = tmp_path / "releases" / name
    out.mkdir(parents=True)
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    con.execute("set TimeZone = 'UTC'")
    files = {}
    for t in ("public_coffee", "public_price_event", "public_roaster", "public_market_weekly"):
        without = (drop or {}).get(t, [])
        if without is None:
            continue
        cols = f"* exclude ({', '.join(without)})" if without else "*"
        rows, held = (change or {}).get(t, "from was"), out.parent / like / f"{t}.parquet"
        source = f"read_parquet('{held}')" if like else t
        files[t] = out / f"{t}.parquet"
        con.execute(
            f"copy (with was as (select {cols} from {source}) {rows}) to '{files[t]}' (format parquet)"
        )
    con.close()
    return served_now(out, files, built_at=at(run_date))


def _changes(tmp_path) -> dict[tuple[str, str, str], int]:
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    rows = con.execute(
        "select table_name, change, reason, count(*) from release_changes group by all"
    ).fetchall()
    con.close()
    return {(t, c, r): n for t, c, r, n in rows}


def _dearer(where: str) -> dict[str, str]:
    """The served price events with one event's price rewritten (+1): a past price changed with nothing to show."""
    return {"public_price_event": f"select * replace (case when {where} then price_usd + 1 else price_usd end "
                                  "as price_usd) from was"}  # fmt: skip


PUBLIC_SEL = ("+public_coffee", "+public_price_event", "+public_roaster", "+public_market_weekly")


def test_every_change_against_the_served_release_has_a_reason(lake, tmp_path):
    """release_changes: the new build's public tables against the served release's, row by row, each change with
    the reason the build can show; release_changes_explained warns on the rest. The case of the 2026-11-02 verdict
    backfill (956abd -> 5060ad): a product reclassified as not coffee leaves with its events, and a coffee whose
    earlier version is now coffee too keeps its row but gets its history re-derived (first_seen moves back, its
    'new' event moves to the earlier run and a 'price' event appears)."""
    rid = "onyxcoffeelab.com"
    flip = {"title": "Venus (Espresso, Drip, Cold Brew) Gift Set"}  # the rules read it as not coffee
    venus = {"title": "Venus Espresso Blend"}
    run(lake, WEEK1, rid, [product("A"), product("P", title="Single Cups Coffee"), product("V", 24.5, coffee=False,
                                                                                         **flip)])  # fmt: skip
    run(
        lake,
        WEEK2,
        rid,
        [product("A"), product("P", title="Single Cups Coffee"), product("V", 28.5, **venus)],
    )
    manifest(lake, WEEK2, [rid])
    build(lake, tmp_path, select=PUBLIC_SEL, tests=False, as_of_run=WEEK2).close()
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    first = con.execute(
        f"select first_seen::varchar from public_coffee where coffee_id = '{rid}:V'"
    ).fetchone()
    assert first == (WEEK2,), "the fixture's first version should read as not coffee"
    con.close()
    served = _release(tmp_path, "b1")
    # The backfill: V's first version now reads as coffee (its title, as a verdict would), P's latest doesn't.
    run(lake, WEEK1, rid, [product("A"), product("P", title="Single Cups Coffee"), product("V", 24.5, **venus)],
        hour=13)  # fmt: skip
    run(lake, WEEK2, rid, [product("A"), product("P", coffee=False, title="Single Cups Mug"),
                           product("V", 28.5, **venus)], hour=13)  # fmt: skip
    r = build(
        lake, tmp_path, check=False, select="+release_changes_explained", as_of_run=WEEK2, served=served
    )
    assert r.returncode == 0 and re.search(r"PASS release_changes_explained", r.stdout), r.stdout[-3000:]
    changes = _changes(tmp_path)
    assert changes[("public_coffee", "removed", "reclassified")] == 1  # P
    assert changes[("public_coffee", "changed", "history_changed")] == 1  # V; A didn't change
    assert changes[("public_price_event", "removed", "coffee_left")] == 1  # P's 'new'
    assert (
        changes[("public_price_event", "added", "history_changed")] == 2
    )  # V: 'new' a week earlier, 'price'
    assert changes[("public_price_event", "removed", "history_changed")] == 1  # V's old 'new'
    assert not any(reason == "unexplained" for _, _, reason in changes)
    from coffeedata import quality

    notes = quality.release_notes(tmp_path / "coffee.duckdb")
    assert any(n.startswith("public_coffee: ") and "removed 1 (reclassified 1)" in n for n in notes), notes
    # An event that changed on a coffee whose own row didn't is unexplained: it warns, and the build still passes.
    r = build(lake, tmp_path, check=False, select="+release_changes_explained", as_of_run=WEEK2,
              served=_release(tmp_path, "b1-dearer", like="b1", change=_dearer("true")))  # fmt: skip
    assert r.returncode == 0 and re.search(r"WARN \d+ release_changes_explained", r.stdout), r.stdout[-3000:]


def test_an_ordinary_week_explains_itself_and_a_rewritten_past_price_does_not(lake, tmp_path):
    """W1 served, then W2: weeks_listed and last_seen advance for every coffee, which is no change at all, and a W1
    price rewritten in the served release (+1) is unexplained: it isn't hidden as a history change."""
    rid = "onyxcoffeelab.com"
    run(lake, WEEK1, rid, [product("A", 20.0), product("B", 18.0)])
    manifest(lake, WEEK1, [rid])
    build(lake, tmp_path, select=PUBLIC_SEL, tests=False, as_of_run=WEEK1).close()
    served = _release(tmp_path, "w1", run_date=WEEK1)
    run(lake, WEEK2, rid, [product("A", 20.0), product("B", 18.0)])
    manifest(lake, WEEK2, [rid])
    r = build(
        lake, tmp_path, check=False, select="+release_changes_explained", as_of_run=WEEK2, served=served
    )
    assert r.returncode == 0 and re.search(r"PASS release_changes_explained", r.stdout), r.stdout[-3000:]
    changes = _changes(tmp_path)
    assert not any(c == "public_coffee" for c, _, _ in changes), (
        changes
    )  # no history_changed for the weekly advance
    assert not any(reason == "unexplained" for _, _, reason in changes), changes
    dearer = _release(
        tmp_path, "w1-dearer", run_date=WEEK1, like="w1", change=_dearer(f"coffee_id = '{rid}:A'")
    )
    r = build(
        lake, tmp_path, check=False, select="+release_changes_explained", as_of_run=WEEK2, served=dearer
    )
    assert r.returncode == 0 and re.search(r"WARN 2 release_changes_explained", r.stdout), r.stdout[-3000:]
    changes = _changes(tmp_path)
    assert changes[("public_price_event", "removed", "unexplained")] == 1
    assert changes[("public_price_event", "added", "unexplained")] == 1
    assert not any(reason == "history_changed" for _, _, reason in changes), changes


def _seed_with(tmp_path, roaster_id: str, column: str, value: str) -> str:
    """The fixture's config folder with one value of one roaster in the seed changed (dbt's var config_dir)."""
    import csv

    from .test_dbt import FIX

    d = tmp_path / f"config-{column}-{value}"
    d.mkdir(exist_ok=True)
    with (FIX / "roasters.csv").open() as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r[column] = value if r["roaster_id"] == roaster_id else r[column]
    with (d / "roasters.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return str(d)


def test_a_roaster_that_becomes_a_chain_leaves_explained_and_comes_back_explained(lake, tmp_path):
    """A roaster that crosses chain_store_threshold leaves public_roaster as `chain` (its coffees as roaster_left, its
    events as coffee_left): the release notes say why, nothing is unexplained. When it stops being a chain it comes
    back with its coffees (first_coffee, roaster_joined, coffee_joined)."""

    def config(locations: str):
        return _seed_with(tmp_path, "intelligentsia.com", "locations", locations)

    for rid in ("onyxcoffeelab.com", "intelligentsia.com"):
        run(lake, WEEK1, rid, [product("A")])
    manifest(lake, WEEK1, ["onyxcoffeelab.com", "intelligentsia.com"])
    week = {"as_of_run": WEEK1}
    build(lake, tmp_path, select=PUBLIC_SEL, tests=False, config_dir=config("3"), **week).close()
    served = _release(tmp_path, "independent", run_date=WEEK1)
    r = build(
        lake,
        tmp_path,
        check=False,
        select="+release_changes_explained",
        config_dir=config("21"),
        served=served,
        **week,
    )
    assert r.returncode == 0 and re.search(r"PASS release_changes_explained", r.stdout), r.stdout[-3000:]
    changes = _changes(tmp_path)
    assert changes[("public_roaster", "removed", "chain")] == 1
    assert changes[("public_coffee", "removed", "roaster_left")] == 1
    assert not any(reason == "unexplained" for _, _, reason in changes), changes
    chain = _release(tmp_path, "chain", run_date=WEEK1)
    r = build(
        lake,
        tmp_path,
        check=False,
        select="+release_changes_explained",
        config_dir=config("3"),
        served=chain,
        **week,
    )
    assert r.returncode == 0 and re.search(r"PASS release_changes_explained", r.stdout), r.stdout[-3000:]
    changes = _changes(tmp_path)
    assert changes[("public_roaster", "added", "first_coffee")] == 1
    assert changes[("public_coffee", "added", "roaster_joined")] == 1
    assert not any(reason == "unexplained" for _, _, reason in changes), changes


@pytest.mark.parametrize("sources", ["osm", "manual-osm-import"])
def test_a_roaster_no_open_source_knows_any_more_leaves_with_that_reason(lake, tmp_path, sources):
    """public_roaster lists a roaster an open source knows (macro is_open_source), and the release notes give the
    same rule as the reason when it stops being one. A source whose name only starts like an open one
    (manual-osm-import) isn't open: it was reported as unexplained, as release_changes had a looser pattern of its
    own."""
    for rid in ("onyxcoffeelab.com", "intelligentsia.com"):
        run(lake, WEEK1, rid, [product("A")])
    manifest(lake, WEEK1, ["onyxcoffeelab.com", "intelligentsia.com"])
    week = {"as_of_run": WEEK1}
    build(
        lake,
        tmp_path,
        select=PUBLIC_SEL,
        tests=False,
        config_dir=_seed_with(tmp_path, "intelligentsia.com", "sources", "curated"),
        **week,
    ).close()
    served = _release(tmp_path, "open", run_date=WEEK1)
    config = _seed_with(tmp_path, "intelligentsia.com", "sources", sources)
    r = build(
        lake,
        tmp_path,
        check=False,
        select="+release_changes_explained",
        config_dir=config,
        served=served,
        **week,
    )
    assert r.returncode == 0 and re.search(r"PASS release_changes_explained", r.stdout), r.stdout[-3000:]
    changes = _changes(tmp_path)
    assert changes[("public_roaster", "removed", "source")] == 1
    assert not any(reason == "unexplained" for _, _, reason in changes), changes


def test_a_served_release_missing_a_column_still_reconciles_and_warns(lake, tmp_path):
    """A release written before a compared column existed reads that column as null: the rest is still reconciled,
    the missing column is reported (change 'schema'), and nothing fails."""
    rid = "onyxcoffeelab.com"
    run(lake, WEEK1, rid, [product("A"), product("B")])
    manifest(lake, WEEK1, [rid])
    build(lake, tmp_path, select=PUBLIC_SEL, tests=False, as_of_run=WEEK1).close()
    served = _release(tmp_path, "w1", run_date=WEEK1, drop={"public_coffee": ["is_wholesale"]})
    run(lake, WEEK2, rid, [product("A"), product("B")])
    manifest(lake, WEEK2, [rid])
    r = build(
        lake, tmp_path, check=False, select="+release_changes_explained", as_of_run=WEEK2, served=served
    )
    assert r.returncode == 0 and re.search(r"WARN 1 release_changes_explained", r.stdout), r.stdout[-3000:]
    changes = _changes(tmp_path)
    assert changes[("public_coffee", "schema", "missing_column:is_wholesale")] == 1
    # No served table at all for one of them: reported too, and that table isn't compared.
    without = _release(tmp_path, "w1-without", run_date=WEEK1, like="w1", drop={"public_roaster": None})
    r = build(
        lake, tmp_path, check=False, select="+release_changes_explained", as_of_run=WEEK2, served=without
    )
    assert r.returncode == 0, r.stdout[-3000:]
    changes = _changes(tmp_path)
    assert changes[("public_roaster", "schema", "missing_table")] == 1
    assert not any(t == "public_roaster" and c != "schema" for t, c, _ in changes), changes


def test_the_reconciliation_runs_after_the_gate_and_never_decides_it(lake, tmp_path, monkeypatch, caplog):
    """covenant runs the report-only nodes (release_changes and its tests) in a step of their own: even an error
    there (here, settings that dbt can't read in that step alone) leaves the build's verdict to the real checks."""
    from covenant.build import steps

    from coffeedata import cli, quality

    run(lake, WEEK2, "onyxcoffeelab.com", [product("A")])
    manifest(lake, WEEK2, ["onyxcoffeelab.com"])
    builds_with(monkeypatch, **ANY_SHARE)
    start, reports = subprocess.run, []

    def report_step_fails(command, *a, **kw):
        if "--select" in command and "tag:report_only+" in command:
            reports.append(command)
            command = [*command, "--vars", "{compared_columns: none}"]
        return start(command, *a, **kw)

    monkeypatch.setattr(steps.subprocess, "run", report_step_fails)
    monkeypatch.setattr(cli, "SERVED_DB", tmp_path / "served.duckdb")
    monkeypatch.setattr(cli, "_today", lambda: WEEK2)
    db = tmp_path / "coffee.duckdb"
    assert cli.cmd_build(argparse.Namespace(db=str(db), run_date=WEEK2)) is True
    con = duckdb.connect(str(db), read_only=True)
    assert quality.release_change_counts(con) == [
        (("release", "not_reconciled", "release_changes_missing"), 1)
    ]
    con.close()
    assert len(reports) == 1 and "release_changes is missing or failed" in caplog.text


def test_a_served_copy_that_is_gone_is_reported_and_stops_no_build(lake, tmp_path, monkeypatch):
    """The lake names the release customers get now, and its tables are no longer there: the next build passes, says of
    each table that it wasn't compared, and calls no row of it new. It is held, as nothing could say what it would lose:
    the served release stays what it was until a person serves this one."""
    from covenant.build import kept, release

    from coffeedata import build, cli, quality

    rid = "onyxcoffeelab.com"
    monkeypatch.setattr(cli, "SERVED_DB", tmp_path / "served.duckdb")
    monkeypatch.setattr(cli, "_today", lambda: WEEK2)
    builds_with(monkeypatch, **ANY_SHARE)
    db = tmp_path / "coffee.duckdb"
    run(lake, WEEK1, rid, [product("A"), product("B")])
    manifest(lake, WEEK1, [rid])
    assert cli.cmd_build(argparse.Namespace(db=str(db), run_date=WEEK1)) is True
    builds = build.home(lake) / "builds"
    first = release.latest_id(builds)
    kept.tables_file(builds / first).unlink()
    run(lake, WEEK2, rid, [product("A"), product("B")])
    manifest(lake, WEEK2, [rid])
    assert cli.cmd_build(argparse.Namespace(db=str(db), run_date=WEEK2)) is False
    assert [passed for _, _, passed in quality.builds(lake)] == [True, True]
    assert release.latest_id(builds) == first
    con = duckdb.connect(str(db), read_only=True)
    assert quality.release_change_counts(con) == [
        ((table, "not_reconciled", "served_copy_gone"), 1) for table in sorted(quality.RECONCILED_TABLES)
    ]
    con.close()


def test_nothing_served_is_nothing_to_reconcile(lake, tmp_path):
    run(lake, WEEK2, "onyxcoffeelab.com", [product("A")])
    r = build(lake, tmp_path, check=False, select="+release_changes_explained")
    assert r.returncode == 0 and re.search(r"PASS release_changes_explained", r.stdout), r.stdout[-3000:]
    assert _changes(tmp_path) == {}


def test_a_group_whose_prices_are_all_one_value_falls_back_to_a_wider_one(lake, tmp_path):
    """MAD 0 makes z undefined: the group falls back (origin, then all coffees) instead of never flagging."""
    same = [product(f"k{i}", 15.0, title=f"Kenya Nyeri Lot {i} Washed Coffee") for i in range(6)]
    odd = product("k9", 150.0, title="Kenya Nyeri Lot 9 Washed Coffee")  # ten times its group
    others = [product(str(i), 12.0 + i, title=f"House Blend {i} Coffee") for i in range(10)]
    run(lake, WEEK2, "r.com", [*same, odd, *others])
    r = build(lake, tmp_path, check=False, select="+price_per_100g_outliers", price_outlier_min_group=5)
    assert r.returncode == 0, r.stdout[-3000:]
    con = duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True)
    flagged = con.execute("select coffee_id, compared_with from main_dbt_test__audit.price_per_100g_outliers")
    assert ("r.com:k9", "all") in flagged.fetchall()
    con.close()
