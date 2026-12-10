from datetime import UTC, datetime

import pytest

from coffeedata import shots


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    idx = {
        "onyxcoffeelab.com:1": "Onyx Coffee Lab Geometry",
        "counterculturecoffee.com:2": "Counter Culture Coffee Hologram",
    }
    monkeypatch.setattr(shots, "_index", lambda lake=None: idx)


def test_log_shot_loose_input_matches_catalog(lake):
    shot, matches = shots.log_shot(
        {
            "coffee": "onyx geometry",
            "in": "18g",
            "out": "38",
            "time": "29s",
            "grind": "15",
            "rating": 4,
            "taste": "Sour",
        },
        lake,
    )
    assert shot.coffee_id == "onyxcoffeelab.com:1" and shot.dose_g == 18 and shot.taste == "sour"
    assert matches[0]["score"] >= 80
    assert len(shots.load_shots(lake)) == 1


def test_ambiguous_match_is_not_auto_linked(lake, monkeypatch):
    monkeypatch.setattr(
        shots,
        "_index",
        lambda lake=None: {"o:1": "Onyx Coffee Lab Geometry", "o:2": "Onyx Coffee Lab Monarch"},
    )
    shot, matches = shots.log_shot(
        {"coffee": "onyx", "dose": 18, "yield": 36, "time": 28, "grind": 10, "rating": 3}, lake
    )
    assert shot.coffee_id is None and len(matches) == 2


def test_invalid_shot_is_rejected(lake):
    with pytest.raises(ValueError):
        shots.log_shot({"coffee": "x", "dose": 80, "yield": 36, "time": 28, "grind": 10, "rating": 3}, lake)
    assert shots.load_shots(lake) == []


def test_corrections_and_retractions_are_new_records(lake):
    shot, _ = shots.log_shot(
        {"coffee_id": "o:1", "dose": 18, "yield": 36, "time": 28, "grind": 10, "rating": 3}, lake
    )
    import time

    time.sleep(1.1)  # records are ordered by logged_at (seconds)
    shots.log_shot(
        {
            "shot_id": shot.shot_id,
            "brewed_at": shot.brewed_at.isoformat(),
            "coffee_id": "o:1",
            "dose": 18,
            "yield": 36,
            "time": 28,
            "grind": 10,
            "rating": 5,
        },
        lake,
    )
    [current] = shots.load_shots(lake)
    assert current.rating == 5
    time.sleep(1.1)
    shots.log_shot(
        {
            "shot_id": shot.shot_id,
            "brewed_at": shot.brewed_at.isoformat(),
            "coffee_id": "o:1",
            "dose": 18,
            "yield": 36,
            "time": 28,
            "grind": 10,
            "rating": 5,
            "deleted": True,
        },
        lake,
    )
    assert shots.load_shots(lake) == []
    assert len(list((lake.root / "shots").glob("*__*.parquet"))) == 3  # nothing was overwritten


def test_suggest_next(lake):
    assert "No shots" in shots.suggest_next("o:1", lake)
    shots.log_shot(
        {
            "coffee_id": "o:1",
            "dose": 18,
            "yield": 36,
            "time": 21,
            "grind": 15,
            "rating": 3,
            "brewed_at": "2026-10-26T08:00:00Z",
        },
        lake,
    )
    assert "finer to 14" in shots.suggest_next("o:1", lake)
    shots.log_shot(
        {
            "coffee_id": "o:1",
            "dose": 18,
            "yield": 36,
            "time": 35,
            "grind": 14.5,
            "rating": 2,
            "taste": "bitter",
            "brewed_at": "2026-10-26T08:05:00Z",
        },
        lake,
    )
    assert "coarser to 15" in shots.suggest_next("o:1", lake)
    shots.log_shot(
        {
            "coffee_id": "o:1",
            "dose": 18,
            "yield": 37,
            "time": 28,
            "grind": 14.75,
            "rating": 5,
            "taste": "balanced",
            "brewed_at": "2026-10-26T08:10:00Z",
        },
        lake,
    )
    advice = shots.suggest_next("o:1", lake)
    assert "in the window" in advice and "best-rated" in advice


ISSUE = """### Coffee

Onyx Geometry

### Grind setting

15

### Dose (g)

18

### Yield (g)

38

### Time (s)

29

### Rating

4 - good

### Taste

balanced

### Water temp (°C)

_No response_

### Milk drink

- [x] This was a milk drink

### Notes

nice
"""


def test_parse_issue_body(lake):
    data = shots.parse_issue_body(ISSUE)
    assert data == {
        "coffee_freetext": "Onyx Geometry",
        "grinder_setting": "15",
        "dose_g": "18",
        "yield_g": "38",
        "time_s": "29",
        "rating": "4",
        "taste": "balanced",
        "is_milk_drink": True,
        "notes": "nice",
    }
    shot, matches = shots.log_shot(data, lake)
    reply = shots.issue_reply(shot, matches, lake)
    assert "onyxcoffeelab.com:1" in reply and "Last shot" in reply


def test_parse_issue_body_invalid():
    data = shots.parse_issue_body("### Coffee\n\nX\n\n### Dose (g)\n\nlots\n")
    with pytest.raises(ValueError):
        shots.Shot(**shots.normalize(data) | {"shot_id": "x", "brewed_at": "2026-10-26T00:00:00Z"})


def test_index_reads_dim_coffee_export(lake, monkeypatch):
    monkeypatch.undo()
    import duckdb

    lake.write_mart(
        "dim_coffee",
        duckdb.connect(),
        "select 'a.com:1' as coffee_id, 'A Roasters' as roaster_name, 'Geometry' as title",
    )
    shots._catalog_cache.clear()
    assert shots._index(lake) == {"a.com:1": "A Roasters Geometry"}


@pytest.mark.parametrize("bad", ["../../escaped", "a/b", "..", "x" * 65])
def test_shot_id_cannot_escape_the_lake(lake, bad):
    with pytest.raises(ValueError):
        shots.log_shot(
            {
                "shot_id": bad,
                "coffee_id": "o:1",
                "dose": 18,
                "yield": 36,
                "time": 28,
                "grind": 10,
                "rating": 3,
            },
            lake,
        )
    assert not any(lake.root.parent.glob("escaped*"))


def test_lake_refuses_paths_outside_root(lake):
    with pytest.raises(ValueError):
        lake.write(
            "shots",
            "shots/../../outside.parquet",
            [{"shot_id": "x", "logged_at": datetime(2026, 10, 27, tzinfo=UTC)}],
        )


def test_numbers_and_flags_from_loose_input():
    out = shots.normalize({"grind": "2,5", "dose": "18.5 g", "time": "28s", "deleted": "false", "milk": "no"})
    assert out["grinder_setting"] == "2.5" and out["dose_g"] == "18.5" and out["time_s"] == "28"
    assert out["deleted"] is False
    with pytest.raises(ValueError):  # a range is rejected, not read as 1819
        shots.Shot(
            **shots.normalize({"dose": "18-19", "yield": 36, "time": 28, "grind": 10, "rating": 4})
            | {"shot_id": "x", "brewed_at": "2026-10-26T00:00:00Z"}
        )


def test_retraction_flag_false_keeps_the_shot(lake):
    shots.log_shot(
        {
            "coffee_id": "o:1",
            "dose": 18,
            "yield": 36,
            "time": 28,
            "grind": 10,
            "rating": 4,
            "deleted": "false",
        },
        lake,
    )
    assert len(shots.load_shots(lake)) == 1


def test_balanced_but_slow_shot_is_not_called_fine(lake):
    shots.log_shot(
        {
            "coffee_id": "o:1",
            "dose": 18,
            "yield": 36,
            "time": 45,
            "grind": 10,
            "rating": 4,
            "taste": "balanced",
            "brewed_at": "2026-10-26T08:00:00Z",
        },
        lake,
    )
    advice = shots.suggest_next("o:1", lake)
    assert "45 s" in advice and "Timing is fine" not in advice and "window. Keep" not in advice


def test_grinder_by_name(lake):
    from datetime import UTC, datetime

    now = datetime(2026, 10, 27, tzinfo=UTC)
    lake.write(
        "equipment",
        "equipment/g1__20261027T000000.parquet",
        [
            {
                "equipment_id": "g1",
                "logged_at": now,
                "kind": "grinder",
                "name": "DF64 V2",
                "scale_min": 0.0,
                "scale_max": 90.0,
                "scale_step": 0.5,
            }
        ],
    )
    shot, _ = shots.log_shot(
        {
            "coffee_id": "o:1",
            "dose": 18,
            "yield": 36,
            "time": 28,
            "grind": 10,
            "rating": 3,
            "grinder_name": "df64 v2",
        },
        lake,
    )
    assert shot.grinder_id == "g1"
    with pytest.raises(ValueError, match="known: DF64 V2"):
        shots.log_shot(
            {
                "coffee_id": "o:1",
                "dose": 18,
                "yield": 36,
                "time": 28,
                "grind": 10,
                "rating": 3,
                "grinder_name": "EK43",
            },
            lake,
        )


def test_issue_form_grinder_field():
    body = ISSUE.replace("### Dose (g)", "### Grinder\n\nDF64 V2\n\n### Dose (g)")
    assert shots.parse_issue_body(body)["grinder_name"] == "DF64 V2"


def test_a_shot_whose_deleted_is_null_is_kept(lake):
    """A record whose deleted is null retracts nothing (only a true deleted does, as in the app's store): load_shots
    keeps the shot, as stg_shots does (`not coalesce(deleted, false)`)."""
    from .lakehelp import old_shot

    old_shot(lake, "kept", "2026-10-20", coffee_freetext="x", deleted=None)
    old_shot(lake, "gone", "2026-10-20", coffee_freetext="x", deleted=True)
    assert [s.shot_id for s in shots.load_shots(lake)] == ["kept"]
