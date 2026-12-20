"""The owner's confirmed moves (eval/redirect_moves): a roaster whose home page redirects off its own site is held,
never crawled, until the owner confirms the host it moved to with POST /api/roasters/{roaster_id}/move. Recorded in
the control plane (control.move_confirmations), audited, idempotent and reversible (action undo), carried by the
next draft's snapshot (`moves`), and passed to dbt as var confirmed_moves by `coffeedata build`."""

import argparse
import json
import re

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from coffeedata import cli, decisions

from .test_admin import B1, W1, build_lake
from .test_admin_actions import audit, chains_published, make, post

URL = "/api/roasters/coastalcoffeecollective.com/move"


@pytest.fixture
def lake(tmp_path):
    """The served release's registry: a roaster held at the domain it moved to, and one on its own site."""
    lake = build_lake(tmp_path / "lake")
    rel = lake.root / "releases" / f"run_date={W1}" / f"build={B1}" / "dim_roaster.parquet"
    pq.write_table(pa.Table.from_pylist([
        {"roaster_id": "coastalcoffeecollective.com", "roaster_name": "Coastal Coffee Collective",
         "status": "moved_unconfirmed", "sources": "overture-2026-10"},
        {"roaster_id": "onyxcoffeelab.com", "roaster_name": "Onyx", "status": "active", "sources": "curated"},
    ]), rel)  # fmt: skip
    chains_published(lake.root)  # no chain flag pending: the draft below is about the move alone
    return lake


def _text(page: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page))


def test_a_move_is_confirmed_with_a_reason_idempotently_and_audited(tmp_path, lake, pg_url):
    app, c, _ = make(tmp_path, lake.root, pg_url)
    body = {"key": "k1", "action": "confirm", "host": "www.RoomServiceCoffee.com", "seen": "none",
            "reason": "rebrand: the same roastery, its products and town"}  # fmt: skip
    r1, r2 = post(c, URL, body), post(c, URL, body)
    assert r1.status_code == 200 and r1.json() == r2.json() == {
        "ok": True,
        "roaster_id": "coastalcoffeecollective.com",
        "action": "confirm",
        "host": "roomservicecoffee.com",
    }
    assert (
        app.state.writes.control.confirmed_moves()["coastalcoffeecollective.com"]["host"]
        == "roomservicecoffee.com"
    )
    rows = [a for a in audit(app) if a["action"] == "move"]
    assert len(rows) == 1 and rows[0]["subject"] == "coastalcoffeecollective.com"
    assert rows[0]["detail"]["host"] == "roomservicecoffee.com" and rows[0]["detail"]["was"] is None
    again = post(c, URL, body | {"key": "k2", "seen": "roomservicecoffee.com"})
    assert again.status_code == 400 and "confirmed already" in again.json()["detail"]
    stale = post(c, URL, body | {"key": "k3", "host": "other.example"})  # saw none, but one is confirmed now
    assert stale.status_code == 409 and "changed after this page loaded" in stale.json()["detail"]


def test_a_confirmation_can_be_taken_back(tmp_path, lake, pg_url):
    app, c, _ = make(tmp_path, lake.root, pg_url)
    nothing = post(c, URL, {"key": "k0", "action": "undo", "seen": "none", "reason": "nothing to undo"})
    assert nothing.status_code == 400 and "no confirmed move" in nothing.json()["detail"]
    post(c, URL, {"key": "k1", "action": "confirm", "host": "roomservicecoffee.com", "seen": "none",
                  "reason": "rebrand"})  # fmt: skip
    undo = post(c, URL, {"key": "k2", "action": "undo", "seen": "roomservicecoffee.com",
                         "reason": "it was a takeover after all"})  # fmt: skip
    assert undo.status_code == 200 and undo.json()["action"] == "undo" and undo.json()["host"] is None
    assert app.state.writes.control.confirmed_moves() == {}
    assert [a["detail"]["action"] for a in audit(app) if a["action"] == "move"] == ["undo", "confirm"]


@pytest.mark.parametrize("body, status, says", [
    ({"action": "maybe", "host": "roomservicecoffee.com", "seen": "none", "reason": "why not"}, 400, "confirm or undo"),
    ({"action": "confirm", "host": "roomservicecoffee.com", "reason": "no seen"}, 400, "Reload the page"),
    ({"action": "confirm", "host": "roomservicecoffee.com", "seen": "none", "reason": ""}, 400, ""),
    ({"action": "confirm", "host": "www.coastalcoffeecollective.com", "seen": "none", "reason": "www"}, 400,
     "own site"),
    ({"action": "confirm", "host": "facebook.com", "seen": "none", "reason": "its page"}, 400, "isn't a store"),
    ({"action": "confirm", "host": "10.0.0.1", "seen": "none", "reason": "an address"}, 400, "isn't a store"),
    ({"action": "confirm", "host": "", "seen": "none", "reason": "no host"}, 400, "isn't a store"),
])  # fmt: skip
def test_a_move_is_refused_without_its_guards(tmp_path, lake, pg_url, body, status, says):
    app, c, _ = make(tmp_path, lake.root, pg_url)
    r = post(c, URL, {"key": "k"} | body)
    assert r.status_code == status and says in r.json()["detail"]
    assert app.state.writes.control.confirmed_moves() == {}
    assert not [a for a in audit(app) if a["action"] == "move" and a["outcome"] == "ok"]


def test_only_a_registry_roaster_s_move_can_be_confirmed(tmp_path, lake, pg_url):
    _, c, _ = make(tmp_path, lake.root, pg_url)
    r = post(c, "/api/roasters/unknown.example/move", {"key": "k", "action": "confirm", "host": "new.example",
                                                        "seen": "none", "reason": "not in the registry"})  # fmt: skip
    assert r.status_code == 400 and "isn't in the served release's registry" in r.json()["detail"]
    assert post(c, "/api/roasters/x%2F..%2Fy/move", {"key": "k2", "action": "undo", "seen": "none",
                                                      "reason": "bad id"}).status_code in (400, 404)  # fmt: skip


def test_the_next_draft_carries_the_confirmed_moves(tmp_path, lake, pg_url):
    """Release lists the move as not yet in the served release; the draft's snapshot (version 3) carries it, and
    the build passes it to dbt. Taking it back before the draft leaves nothing to build."""
    _, c, _ = make(tmp_path, lake.root, pg_url)
    post(c, URL, {"key": "k1", "action": "confirm", "host": "roomservicecoffee.com", "seen": "none",
                  "reason": "rebrand"})  # fmt: skip
    release = _text(c.get("/part/release").text)
    assert "1 confirmed move not in it" in release
    assert "coastalcoffeecollective.com is crawled at roomservicecoffee.com" in release
    d = post(c, "/api/drafts", {"key": "k2"})
    assert d.status_code == 200, d.text
    doc = json.loads((tmp_path / "snapshots" / decisions.key(d.json()["snapshot_id"])).read_text())
    assert doc["version"] == decisions.MOVES_VERSION
    assert decisions.confirmed_moves(doc) == [
        {"roaster_id": "coastalcoffeecollective.com", "host": "roomservicecoffee.com"}
    ]


def test_with_nothing_confirmed_there_is_nothing_to_build(tmp_path, lake, pg_url):
    _, c, _ = make(tmp_path, lake.root, pg_url)
    post(c, URL, {"key": "k1", "action": "confirm", "host": "roomservicecoffee.com", "seen": "none",
                  "reason": "rebrand"})  # fmt: skip
    post(c, URL, {"key": "k2", "action": "undo", "seen": "roomservicecoffee.com", "reason": "not yet"})
    r = post(c, "/api/drafts", {"key": "k3"})
    assert r.status_code == 400 and "Nothing to build" in r.json()["detail"]


@pytest.mark.parametrize(
    "moves", [None, [{"roaster_id": "coastalcoffeecollective.com", "host": "roomservicecoffee.com"}]]
)
def test_the_build_passes_the_snapshots_moves_to_dbt(moves, monkeypatch, tmp_path):
    """`coffeedata build` hands the snapshot's confirmed moves to dbt (var confirmed_moves; none: an empty list), so
    int_roaster_state decides what the crawl decides from the served snapshot (registry.current)."""
    from coffeedata.lake import Lake

    lake = Lake(str(tmp_path / "lake"))
    snaps = tmp_path / "snapshots"
    monkeypatch.setenv("COFFEEDATA_SNAPSHOTS", str(snaps))
    doc = decisions.snapshot("s1", "t", [], chains=[] if moves else None, moves=moves)
    (snaps / "snapshots").mkdir(parents=True)
    (snaps / decisions.key("s1")).write_text(json.dumps(doc, sort_keys=True))
    seen = {}

    class Stop(Exception):
        pass

    def fake_build(_lake, _db, extra=None):
        seen.update(extra or {})
        raise Stop

    monkeypatch.setattr(cli, "dbt_build", fake_build)
    args = argparse.Namespace(db=str(tmp_path / "coffee.duckdb"), run_date="2026-10-19", accept_volume_change=False,
                              draft="d1", snapshot="s1", snapshot_sha256=decisions.digest(doc))  # fmt: skip
    with pytest.raises(Stop):
        cli._build(args, lake, tmp_path / "coffee.duckdb", "2026-10-19", "b1", None)
    assert seen["confirmed_moves"] == (moves or [])
