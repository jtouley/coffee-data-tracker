"""A roaster that opts out is gone with the next build, however much of a table it was, and that build still holds what
was lost beside it (#413). Whole builds through the gate; what the gate itself counts is covenant's to test."""

import argparse
import json
from datetime import UTC, datetime

import duckdb

from coffeedata import build, cli, quality

from .lakehelp import ANY_SHARE, builds_with, needs_dbt, probe, product, run

SERVED = ("public_coffee", "public_roaster", "public_price_event", "dim_coffee", "fct_price_event")


@needs_dbt
def test_an_opt_out_is_served_at_once_and_a_loss_beside_one_is_held(lake, monkeypatch, tmp_path):
    """Two roasters ask: `big` itself, and the second address of `store`, whose rows stood under its first one. Then
    `small` asks in the week in which another roaster's rows go because its host was read as somebody else's."""
    builds_with(monkeypatch, **ANY_SHARE)
    monkeypatch.setattr(cli, "SERVED_DB", tmp_path / "served.duckdb")
    monkeypatch.setenv("COFFEEDATA_LAKE", str(lake.root))

    def known(rid, **more):
        added = datetime(2026, 10, 1 + bool(more), tzinfo=UTC)
        row = {"added_at": added, "source": "manual" if more else "overture", "roaster_id": rid, "name": rid}
        lake.write("registry", f"registry/source={row['source']}/{rid}.parquet", [row | more])

    def week(day, roasters):
        monkeypatch.setattr(cli, "_today", lambda: day)
        for rid in roasters:
            run(lake, day, rid, [product(str(n)) for n in range(5)])
        args = argparse.Namespace(db=str(tmp_path / "coffee.duckdb"), run_date=day, accept_volume_change=True)
        return cli.cmd_build(args)

    def record():
        """The newest build's table of what changed."""
        newest = quality.builds(lake)[-1][0]
        folder = build.home(lake) / "builds" / newest
        return {
            n.partition(".")[2]: t
            for n, t in json.loads((folder / "diff.json").read_text())["tables"].items()
        }

    def taken(change):
        found = change["past"]["taken"]
        return change["past"]["gone"], found["rows"], found["names"]

    def published():
        file = quality.release_files(lake, quality.served(lake)["build_id"])["public_roaster"]
        return {r for (r,) in duckdb.sql(f"select roaster_id from '{file}'").fetchall()}

    big, store, small, stays, lost = (f"{n}.example" for n in ("big", "store", "small", "stays", "lost"))
    everyone = (big, store, small, stays, lost)
    for rid in (*everyone, "store-two.example"):
        known(rid)
        probe(lake, "2026-10-18", rid, final_host=store if rid == "store-two.example" else None)
    assert week("2026-10-19", everyone) is True
    assert published() == {*everyone}

    known(big, opted_out=True)
    known("store-two.example", opted_out=True)
    assert week("2026-10-26", (small, stays, lost)) is True
    assert published() == {small, stays, lost}
    found = record()
    assert {n: taken(found[n]) for n in SERVED} == {
        "public_coffee": (10, 10, 2), "public_roaster": (2, 2, 2), "public_price_event": (10, 10, 2),
        "dim_coffee": (5, 5, 1), "fct_price_event": (5, 5, 1),  # big's stay there, flagged, and were never public again
    }  # fmt: skip

    known(small, opted_out=True)
    probe(lake, "2026-10-27", lost, final_host=stays)
    assert week("2026-11-02", (stays,)) is False
    assert published() == {small, stays, lost}  # the release of the week before
    assert taken(record()["public_coffee"]) == (10, 5, 1)
