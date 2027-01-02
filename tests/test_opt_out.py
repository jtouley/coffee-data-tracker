"""A roaster that opts out is gone with the next build, however much of a table it was, and that build still holds what
was lost beside it (#413). Whole builds through the gate; what the gate itself counts is covenant's to test."""

import argparse
import json
import logging
from datetime import UTC, datetime

import duckdb
import pytest

from coffeedata import build, cli, decisions, quality, rules

from .lakehelp import ANY_SHARE, builds_with, needs_dbt, probe, product, run

SERVED = ("public_coffee", "public_roaster", "public_price_event", "dim_coffee", "fct_price_event")
BIG, STORE, SMALL, STAYS, LOST = (f"{n}.example" for n in ("big", "store", "small", "stays", "lost"))
EVERYONE = (BIG, STORE, SMALL, STAYS, LOST)
SECOND = "store-two.example"  # STORE's other address


class Weeks:
    """Weekly builds of one lake, as `coffeedata build` makes them."""

    def __init__(self, lake, monkeypatch, tmp_path):
        self.lake, self.monkeypatch, self.tmp = lake, monkeypatch, tmp_path

    def known(self, rid, **more):
        added = datetime(2026, 10, 1 + bool(more), tzinfo=UTC)
        row = {"added_at": added, "source": "manual" if more else "overture", "roaster_id": rid, "name": rid}
        self.lake.write("registry", f"registry/source={row['source']}/{rid}.parquet", [row | more])

    def everyone(self):
        for rid in (*EVERYONE, SECOND):
            self.known(rid)
            probe(self.lake, "2026-10-18", rid, final_host=STORE if rid == SECOND else None)

    def build(self, day, roasters=(), limit=None):
        """`limit`: the admin's setting, in the snapshot this build is handed (none: the served build's)."""
        self.monkeypatch.setattr(cli, "_today", lambda: day)
        for rid in roasters:
            run(self.lake, day, rid, [product(str(n)) for n in range(5)])
        args = argparse.Namespace(db=str(self.tmp / "coffee.duckdb"), run_date=day, accept_volume_change=True)
        if limit is not None:
            doc = decisions.snapshot(f"s{limit}", "t", [], rules.default() | {"opt_outs_a_build": limit})
            path = self.tmp / "snapshots" / decisions.key(doc["snapshot_id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(doc))
            self.monkeypatch.setenv("COFFEEDATA_SNAPSHOTS", str(self.tmp / "snapshots"))
            args.snapshot, args.snapshot_sha256 = doc["snapshot_id"], decisions.digest(doc)
        return cli.cmd_build(args)

    def newest(self):
        return build.home(self.lake) / "builds" / quality.builds(self.lake)[-1][0]

    def record(self):
        """The newest build's table of what changed."""
        found = json.loads((self.newest() / "diff.json").read_text())["tables"]
        return {n.partition(".")[2]: t for n, t in found.items()}

    def listed(self):
        """The newest build's dec_opted_out: each id, and whether it asked itself."""
        with duckdb.connect(str(build.warehouse(self.lake, self.newest().name)), read_only=True) as con:
            return dict(con.execute("select roaster_id, asked from main.dec_opted_out").fetchall())

    def published(self):
        file = quality.release_files(self.lake, quality.served(self.lake)["build_id"])["public_roaster"]
        return {r for (r,) in duckdb.sql(f"select roaster_id from '{file}'").fetchall()}


@pytest.fixture
def weeks(lake, monkeypatch, tmp_path):
    builds_with(monkeypatch, **ANY_SHARE)
    monkeypatch.setattr(cli, "SERVED_DB", tmp_path / "served.duckdb")
    monkeypatch.setenv("COFFEEDATA_LAKE", str(lake.root))
    return Weeks(lake, monkeypatch, tmp_path)


def taken(change):
    found = change["past"]["taken"]
    return change["past"]["gone"], found["rows"], found["names"]


@needs_dbt
def test_an_opt_out_is_served_at_once_and_a_loss_beside_one_is_held(weeks, caplog):
    """Two roasters ask: BIG itself, and the second address of STORE, whose rows stood under its first one. Then
    SMALL asks in the week in which another roaster's rows go because its host was read as somebody else's."""
    weeks.everyone()
    assert weeks.build("2026-10-19", EVERYONE) is True
    assert weeks.published() == {*EVERYONE}

    weeks.known(BIG, opted_out=True)
    weeks.known(SECOND, opted_out=True)
    caplog.set_level(logging.INFO, "coffeedata.build")
    assert weeks.build("2026-10-26", (SMALL, STAYS, LOST)) is True
    assert weeks.published() == {SMALL, STAYS, LOST}
    assert weeks.listed() == {BIG: True, SECOND: True, STORE: False}
    # BIG and STORE lost rows (SECOND never had any), and STORE never asked itself: counts, never who
    (said,) = (m for m in caplog.messages if m.startswith("opt-outs:"))
    assert said == "opt-outs: 32 rows were excused, of 2 roaster ids; 1 of those didn't ask themselves"
    found = weeks.record()
    assert {n: taken(found[n]) for n in SERVED} == {
        "public_coffee": (10, 10, 2), "public_roaster": (2, 2, 2), "public_price_event": (10, 10, 2),
        "dim_coffee": (5, 5, 1), "fct_price_event": (5, 5, 1),  # BIG's stay there, flagged, and were never public again
    }  # fmt: skip

    weeks.known(SMALL, opted_out=True)
    probe(weeks.lake, "2026-10-27", LOST, final_host=STAYS)
    assert weeks.build("2026-11-02", (STAYS,)) is False
    assert weeks.published() == {SMALL, STAYS, LOST}  # the release of the week before
    assert taken(weeks.record()["public_coffee"]) == (10, 5, 1)


@needs_dbt
def test_a_store_that_only_now_redirects_to_one_that_opted_out_is_not_excused(weeks):
    """STAYS never asked, and the release had it as a store of its own: that its host now answers as BIG's doesn't
    make its rows an opt-out's."""
    weeks.everyone()
    assert weeks.build("2026-10-19", EVERYONE) is True
    weeks.known(BIG, opted_out=True)
    probe(weeks.lake, "2026-10-20", STAYS, final_host=BIG)
    assert weeks.build("2026-10-26", (STORE, SMALL, LOST)) is False
    assert weeks.published() == {*EVERYONE}
    assert weeks.listed() == {BIG: True}
    assert taken(weeks.record()["public_coffee"]) == (10, 5, 1)


@needs_dbt
def test_the_first_build_lists_only_who_asked(weeks):
    """Nothing was served, so no release says that two ids were one store: the build is served all the same."""
    weeks.everyone()
    weeks.known(BIG, opted_out=True)
    weeks.known(SECOND, opted_out=True)
    assert weeks.build("2026-10-19", EVERYONE) is True
    assert weeks.published() == {SMALL, STAYS, LOST}
    assert weeks.listed() == {BIG: True, SECOND: True}


@needs_dbt
def test_the_admins_limit_decides_how_many_ids_one_build_may_leave_out(weeks):
    """Two ids lose their public rows. The build is held at 1, at 0 and where the build is given no number, and
    served at 2."""
    weeks.everyone()
    assert weeks.build("2026-10-19", EVERYONE) is True
    weeks.known(BIG, opted_out=True)
    weeks.known(SECOND, opted_out=True)
    for limit in (1, 0):
        assert weeks.build("2026-10-26", (SMALL, STAYS, LOST), limit=limit) is False, limit
    given = rules.dbt_var
    with weeks.monkeypatch.context() as m:
        m.setattr(
            rules, "dbt_var", lambda doc: {k: v for k, v in given(doc).items() if k != "opt_outs_a_build"}
        )
        assert weeks.build("2026-10-26") is False
    assert weeks.published() == {*EVERYONE}
    assert weeks.build("2026-10-26", limit=2) is True
    assert weeks.published() == {SMALL, STAYS, LOST}
