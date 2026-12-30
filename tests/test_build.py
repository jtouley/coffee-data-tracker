"""The main build on covenant (src/coffeedata/build.py) and what this repository's readers get of it (releases.py):
the lake's files a build reads, the release that was served before covenant, going back, and the rows and pointer a
push writes. A whole build with dbt is in test_quality.py, test_drafts.py and test_smoke_dbt.py."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from shutil import copyfile
from types import SimpleNamespace

import duckdb
import pytest
from covenant.build import release
from covenant.build import run as covenant_run
from covenant.files import read_records
from covenant.lake.exports import Event
from covenant.lake.secrets import SecretFound, refuse

from coffeedata import build, quality, releases
from coffeedata.lake import Lake

from .lakehelp import build_rows, product, run

GATE = "test.coffeedata.verdicts_cover_catalog"
W1, W2, W3 = "20261020T060000-aaaaaa", "20261027T060000-bbbbbb", "20261103T060000-cccccc"
W4 = "20261110T060000-dddddd"


@pytest.fixture(autouse=True)
def _apart(tmp_path, monkeypatch):
    """The dataset's files a remote lake reads are kept in the test's own folder, and nobody is asked for a commit."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COFFEEDATA_ALLOW_RULES_ONLY", raising=False)


def _before(
    lake, build_id: str, *, gate: str | None = "pass", passed: bool = True, draft: bool = False
) -> None:
    """A release as `coffeedata build` left it before covenant: its record and its tables."""
    at = datetime.strptime(build_id[:15], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    monday = date.fromordinal(at.date().toordinal() - 1).isoformat()
    ran = json.dumps({"args": {"vars": {"verdict_model": "m", "require_verdicts": True}}, "results": []})
    rows = [{"kind": "build", "unique_id": "build", "status": "pass" if passed else "fail"},
            {"kind": "artifact", "unique_id": "run_results.build.json", "payload": ran}]  # fmt: skip
    if gate:
        rows.append({"kind": "node", "unique_id": GATE, "status": gate})
    if draft:
        rows.append({"kind": "draft", "unique_id": "d1"})
    lake.write("builds", f"builds/run_date={monday}/build={build_id}.parquet",
               build_rows(build_id, monday, *rows, built_at=at))  # fmt: skip
    folder = lake.root / f"releases/run_date={monday}/build={build_id}"
    folder.mkdir(parents=True)
    for t in quality.RELEASE_TABLES:
        duckdb.sql(
            f"copy (select '{build_id}' as release_build_id, date '{monday}' as release_run_date, '{t}' as name) "
            f"to '{folder / t}.parquet' (format parquet)"
        )


def _serve_before(lake, build_id: str, at: datetime | None = None) -> None:
    """It was served then: a row of serving_log and the pointer."""
    made = datetime.strptime(build_id[:15], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    at, monday = at or made, date.fromordinal(made.date().toordinal() - 1)
    row = {"served_at": at, "action": "serve", "build_id": build_id, "run_date": monday, "reason": "weekly"}
    lake.write("serving_log", f"serving_log/serve_id={at:%Y%m%dT%H%M%S}-{build_id}.parquet", [row])
    (lake.root / "marts").mkdir(exist_ok=True)
    duckdb.sql(
        f"copy (select '{build_id}' as build_id, '{monday}' as run_date, timestamptz '{at.isoformat()}' as served_at, "
        "'weekly' as reason) "
        f"to '{lake.root}/marts/release.parquet' (format parquet)"
    )


def _log(lake) -> list[tuple]:
    """By the build too: covenant writes a move's time to the second, and two of a test fall into one."""
    return (
        lake.connect()
        .execute(f"select action, build_id, previous_build_id, reason from {lake.scan('serving_log')} order by served_at, build_id")
        .fetchall()
    )  # fmt: skip


def test_the_release_served_before_covenant_is_taken_in_with_the_one_before_it(lake):
    for b in (W1, W2, W3):
        _before(lake, b)
        _serve_before(lake, b)
    assert build.ready(lake) == W3
    builds = build.home(lake) / "builds"
    assert {p.name for p in builds.iterdir() if p.is_dir()} == {W2, W3}  # not every release there ever was
    assert build.ready(lake) == W3  # once: the next job finds it
    build.push(lake)
    # Taken in is not served again: the log has it from the build that served it.
    assert [r[:2] for r in _log(lake)] == [("serve", W1), ("serve", W2), ("serve", W3)]
    assert quality.served(lake)["build_id"] == W3

    assert build.rollback(lake, None, "bad prices") == W2
    build.push(lake)
    assert _log(lake)[-1] == ("rollback", W2, W3, "bad prices")
    assert quality.served(lake)["build_id"] == W2
    # An older one is taken in when it is asked for.
    assert build.rollback(lake, W1, "that too") == W1
    con = duckdb.connect(str(build.served_tables(lake, lake.root.parent / "served.duckdb")), read_only=True)
    assert con.execute("select distinct release_build_id from public_coffee").fetchall() == [(W1,)]
    con.close()


def _marts(lake) -> set[str]:
    """The releases that the marts' rows are of."""
    marts = [p for p in (lake.root / "marts").glob("*.parquet") if p.stem in quality.SERVED_MARTS]
    assert len(marts) == len(quality.SERVED_MARTS)
    return {b for p in marts for (b,) in duckdb.sql(f"select release_build_id from '{p}'").fetchall()}


@pytest.fixture
def back_again(lake):
    """covenant served W2. An image from before it then built and served W3: the marts, their pointer and a row of
    serving_log, and nothing in covenant's own folder."""
    for b in (W1, W2):
        _before(lake, b)
        _serve_before(lake, b)
    build.ready(lake)
    build.rollback(lake, W1, "a move of covenant's own")
    build.rollback(lake, W2, "and back")
    build.push(lake)
    assert _marts(lake) == {W2}
    _before(lake, W3)
    _serve_before(lake, W3, at=datetime.now(UTC) + timedelta(minutes=1))
    for t in quality.SERVED_MARTS:
        copyfile(quality.release_files(lake, W3)[t], lake.root / f"marts/{t}.parquet")
    return lake


def test_what_an_image_from_before_covenant_served_since_is_gone_on_from(back_again, monkeypatch):
    lake, seen = back_again, []
    builds, log = build.home(back_again) / "builds", _log(back_again)
    assert release.latest_id(builds) == W2
    assert build.ready(lake) == W3
    assert build.ready(lake) == W3  # and once
    assert [(e["from"], e["to"], e["reason"]) for e in release.serving_log(builds) if e["to"] == W3] == [
        (W2, W3, releases.TAKEN_UP)
    ]

    # The next build is compared with it, and one that is held leaves customers' files as they were.
    def held(found, at, **k):
        seen.append(release.latest_id(at / "builds"))
        release.hold(at / "builds", "build-1", "9 rows went")
        raise covenant_run.BuildHeld("build-1", "9 rows went")

    pointer = (lake.root / "marts/release.parquet").read_bytes()
    made = _made(lake, monkeypatch, held)
    assert (seen, made.served) == ([W3], False)
    build.push(lake)
    assert _marts(lake) == {W3} and (lake.root / "marts/release.parquet").read_bytes() == pointer
    assert _log(lake) == log  # it served it, and says so already

    # A later one is served: going back finds it, and the one before it after that.
    _before(lake, W4)
    build._take_in(lake, build.project(lake), W4)
    release.serve(builds, W4, reason="passed its tests")
    assert build.rollback(lake, None, "bad prices") == W3
    build.push(lake)
    assert _marts(lake) == {W3} and quality.served(lake)["build_id"] == W3
    assert ("rollback", W3, W4, "bad prices") in _log(lake)
    assert build.rollback(lake, None, "that too") == W2


def test_an_image_from_before_covenant_may_go_back_to_a_release_covenant_knows(back_again):
    """Its `rollback` is a move too, and to a release that is here already nothing is taken in."""
    lake = back_again
    _serve_before(lake, W1, at=datetime.now(UTC) + timedelta(minutes=2))
    assert build.ready(lake) == W1
    before = _log(lake)
    build.push(lake)
    assert _log(lake) == before and quality.served(lake)["build_id"] == W1


def test_an_image_from_before_covenant_may_go_back_to_a_build_covenant_made(back_again):
    """The lake has that build's record and tables like any other's; serving_log keeps the one row the old image wrote."""
    lake = back_again
    made = build.home(lake) / f"builds/{W1}/manifest.json"
    manifest = json.loads(made.read_text())
    assert "adopted" in manifest["notes"]
    made.write_text(json.dumps(manifest | {"notes": {"run_date": "2026-10-19", "verdicts": {}}}))
    _serve_before(lake, W1, at=datetime.now(UTC) + timedelta(minutes=2))
    before, pointer = _log(lake), (lake.root / "marts/release.parquet").read_bytes()
    assert build.ready(lake) == W1
    build.push(lake)
    assert _log(lake) == before and (lake.root / "marts/release.parquet").read_bytes() == pointer


def test_a_move_that_is_not_pushed_yet_stays(lake):
    """marts/release.parquet still names the release before: covenant's move is the later one."""
    for b in (W1, W2):
        _before(lake, b)
        _serve_before(lake, b)
    build.ready(lake)
    build.rollback(lake, W1, "bad prices")
    assert quality.served(lake)["build_id"] == W2
    said = release.serving_log(build.home(lake) / "builds")
    assert build.ready(lake) == W1
    build.push(lake)
    assert build.ready(lake) == W1 and quality.served(lake)["build_id"] == W1
    assert release.serving_log(build.home(lake) / "builds") == said


def test_a_release_whose_verdicts_were_not_checked_is_not_gone_back_to(lake):
    """The 2026-11-09 release: every test it had passed, and the verdicts' gate never ran."""
    for b, gate in ((W1, "pass"), (W2, None), (W3, "pass")):
        _before(lake, b, gate=gate)
        _serve_before(lake, b)
    build.ready(lake)
    with pytest.raises(ValueError, match="verdicts_cover_catalog"):
        build.rollback(lake, W2, "asked for by name")
    assert build.rollback(lake, None, "the one before") == W1  # passed over
    assert build.rollback(lake, W2, "a fork without a key", rules_only=True) == W2


def test_a_failed_build_and_an_unpublished_draft_from_before_are_not_gone_back_to(lake):
    _before(lake, W1, passed=False)
    _before(lake, W2, draft=True)
    _before(lake, W3)
    _serve_before(lake, W3)
    build.ready(lake)
    with pytest.raises(ValueError, match="passed its checks"):
        build.rollback(lake, W1, "no")
    with pytest.raises(ValueError, match="never published"):
        build.rollback(lake, W2, "no")
    with pytest.raises(ValueError, match="keeps no release"):
        build.rollback(lake, "20260101T060000-dddddd", "no")


def test_a_lake_where_nothing_was_ever_served_has_nothing_to_take_in(lake):
    assert build.ready(lake) is None
    with pytest.raises(ValueError, match="no release is served yet"):
        build.rollback(lake, "served", "again")


def test_the_named_override_drops_the_verdicts_gate_on_a_local_lake_alone(lake):
    asked = lambda lk, **k: build.project(lk, **k).config.build.servable_if  # noqa: E731
    remote = SimpleNamespace(url="hf://datasets/someone/coffee-x", remote=True)
    assert asked(lake) == [build.GATE] and asked(lake, rules_only=True) == []
    assert asked(remote) == asked(remote, rules_only=True) == [build.GATE]


def test_the_remote_is_the_lake_in_use(lake, monkeypatch):
    there = build.project(
        SimpleNamespace(url="hf://datasets/someone/coffee-x@abc", remote=True)
    ).config.remote
    assert (there.store, there.owner, list(there.datasets)) == ("huggingface", "someone", ["coffee-x"])
    held = there.datasets["coffee-x"]
    assert build.project(lake).config.remote.datasets == {"lake": held}  # the same exports, into the folder


def test_an_image_without_its_commit_still_builds(lake, monkeypatch):
    monkeypatch.setenv("COFFEEDATA_GIT_SHA", "unknown")
    assert build.project(lake).config.build.commit_from is None
    monkeypatch.setenv("COFFEEDATA_GIT_SHA", "a" * 40)
    assert build.project(lake).config.build.commit_from == "COFFEEDATA_GIT_SHA"


def test_a_remote_lakes_files_are_of_one_state_with_what_is_staged_here_over_them(tmp_path, monkeypatch):
    lake = Lake("hf://datasets/someone/coffee-x", staging=tmp_path / "staging")
    run(lake, "2026-10-26", "a.com", [product("A")])
    [staged] = [p.name for p in (lake.root / "snapshots/run_date=2026-10-26").glob("*.parquet")]
    (tmp_path / "held").write_bytes(b"x")
    asked = []

    def fetch(store, dataset, patterns, cache):
        asked.append((dataset, getattr(store, "revision", None), list(patterns)))
        names = ["snapshots/run_date=2026-10-19/a.parquet", f"snapshots/run_date=2026-10-26/{staged}",
                 "snapshots/run_date=2026-10-19/deep/b.parquet", "builds/run_date=2026-10-19/build=b.parquet"]  # fmt: skip
        return build.fixed.Fixed("s1", dict.fromkeys(names, tmp_path / "held"))

    monkeypatch.setattr(build.fixed, "fetch", fetch)
    files = build.lake_files(lake, ["snapshots", "builds", "equipment"])
    dated = {n for n in files["snapshots"] if "0000-00-00" not in n}  # beside the empty file with the columns
    assert dated == {"run_date=2026-10-19/a.parquet", f"run_date=2026-10-26/{staged}"}
    assert files["snapshots"][f"run_date=2026-10-26/{staged}"].read_bytes() != b"x"  # this machine's copy
    assert list(files["equipment"]) == ["equipment_id=schema.parquet"]  # the dataset has nothing of it yet
    # One fetch for every table, and of builds/ only this repository's own record, not covenant's.
    [(name, revision, patterns)] = asked
    assert (name, revision) == ("someone/coffee-x", None) and "builds/run_date=*/*.parquet" in patterns
    # A staged file that a publish has sent since is still here for the build.
    copy = files["snapshots"][f"run_date=2026-10-26/{staged}"]
    (lake.root / "snapshots/run_date=2026-10-26" / staged).unlink()
    assert copy.is_file()

    build.lake_files(Lake("hf://datasets/someone/coffee-x@abc", staging=tmp_path / "other"), ["equipment"])
    assert asked[-1][1] == "abc"


LIKE_A_KEY = "pass" + "word: roast2026"


@pytest.mark.parametrize(("column", "sent"), [("title", True), ("name", False)])
def test_a_stores_words_that_look_like_a_password_do_not_hold_back_a_release(lake, column, sent):
    for b in (W1, W2):
        _before(lake, b)
        _serve_before(lake, b)
    [table] = lake.root.glob(f"releases/*/build={W2}/dim_coffee.parquet")
    duckdb.sql(f"copy (select * exclude (name), '{LIKE_A_KEY}' as {column} from '{table}') to '{table}'")
    build.ready(lake)
    build.rollback(lake, W1, "away")
    build.rollback(lake, W2, "and back, so that the marts are written again")
    if not sent:
        with pytest.raises(SecretFound, match=column):
            build.push(lake)
        return
    build.push(lake)
    marts = duckdb.sql(f"select {column} from '{lake.root}/marts/dim_coffee.parquet'")
    assert marts.fetchall() == [(LIKE_A_KEY,)]


RELEASE = "releases/run_date=2026-12-21/build=b"


@pytest.mark.parametrize(
    ("name", "file", "column", "sent"),
    [
        (f"{RELEASE}/ops/product_decisions.parquet", "a.parquet", "tags", True),
        (f"{RELEASE}/ops/product_decisions.parquet", "a.parquet", "reason", False),
        (f"{RELEASE}/ops/mart_flags.parquet", "a.parquet", "evidence", True),
        ("marts/dim_coffee.parquet", "main.dim_coffee.parquet", "tasting_notes", True),
        ("marts/dim_coffee.parquet", "main.dim_coffee.parquet", "release_build_id", False),
        ("builds/b/dbt/a.parquet", "a.parquet", "title", False),
    ],
)
def test_only_the_columns_with_a_stores_words_are_excused(tmp_path, lake, name, file, column, sent):
    """As a push names them: a table covenant writes by its name, a file of releases.py by its path."""
    remote = build.project(lake).config.remote
    for text, goes in ((LIKE_A_KEY, sent), ("hf" + "_" + "a1" * 17, False)):
        duckdb.sql(f"copy (select '{text}' as {column}) to '{tmp_path / file}' (format parquet)")
        with nullcontext() if goes else pytest.raises(SecretFound, match=column):
            refuse({name: tmp_path / file}, remote.not_secret, remote.secret_shapes)


def test_nothing_is_pushed_to_one_revision_of_the_dataset(tmp_path, monkeypatch):
    monkeypatch.setenv("COFFEEDATA_BUILDS", str(tmp_path / "covenant"))
    lake = Lake("hf://datasets/someone/coffee-x@abc", staging=tmp_path / "staging")
    assert build.push(lake) == 0  # no build was made here
    (tmp_path / "covenant" / "builds").mkdir(parents=True)
    with pytest.raises(ValueError, match="one revision"):
        build.push(lake)


def _made(lake, monkeypatch, ends) -> build.Made:
    monkeypatch.setattr(covenant_run, "build", ends)
    return build.make(lake, build.Inputs({"today": "2026-10-27"}))


def test_a_held_build_passed_and_names_the_way_to_serve_it(lake, monkeypatch):
    def held(*a, **k):
        raise covenant_run.BuildHeld("build-1", "build-1 passed its tests, but LATEST stays on build-0: 9 rows went. "
                                                "If that is right: coffeedata build --accept-shrink build-1")  # fmt: skip

    made = _made(lake, monkeypatch, held)
    assert (made.build_id, made.passed, made.served) == ("build-1", True, False)
    assert "9 rows went" in made.said and made.said.endswith("coffeedata rollback --to build-1")


def test_a_build_dbt_never_ran_for_is_an_error_and_a_failed_one_is_a_result(lake, monkeypatch):
    def refused(*a, **k):
        raise covenant_run.BuildFailed("Generated models differ from the contracts")

    with pytest.raises(covenant_run.BuildFailed, match="differ"):
        _made(lake, monkeypatch, refused)

    runs = build.home(lake) / "builds" / "runs.jsonl"

    def failed(*a, **k):
        runs.parent.mkdir(parents=True, exist_ok=True)
        runs.write_text(json.dumps({"build_id": "build-2"}) + "\n")
        raise covenant_run.BuildFailed("a rule failed")

    made = _made(lake, monkeypatch, failed)
    assert read_records(runs) and (made.build_id, made.passed, made.served) == ("build-2", False, False)


def _event(tmp_path, action: str, reason: str, *, in_use=True, **record) -> Event:
    directory = tmp_path / "build-1"
    directory.mkdir(exist_ok=True)
    record = {"notes": {"run_date": "2026-10-26"}} | record
    (directory / "manifest.json").write_text(json.dumps(record))
    entry = {"at": "2026-10-27T06:30:00+00:00", "action": action, "from": "build-0", "to": "build-1", "who": "someone",
             "reason": reason, "run": "https://github.com/me/coffee/actions/runs/77"}  # fmt: skip
    return Event("release", "build-1", directory, entry, in_use)


@pytest.mark.parametrize(
    ("action", "said", "logged", "why"),
    [
        ("serve", "passed its tests", "serve", "build for 2026-10-26"),
        ("serve_draft", "gift sets [passed its tests]", "publish", "gift sets"),
        ("rollback", "bad prices", "rollback", "bad prices"),
        ("reexport", "for Snowflake", "reexport", "for Snowflake"),
    ],
)
def test_a_move_is_a_row_of_serving_log_and_names_the_release_in_use(tmp_path, action, said, logged, why):
    files = releases.files(_event(tmp_path, action, said), tmp_path)
    [name] = [n for n in files if n.startswith("serving_log/")]
    row = duckdb.sql(f"select * from '{files[name]}'").fetchall()[0]
    assert row[1:] == (logged, "build-1", date(2026, 10, 26), why, "someone", "build-0", "77",
                       "https://github.com/me/coffee/actions/runs/77")  # fmt: skip
    served = duckdb.sql(
        f"select build_id, run_date, reason from '{files['marts/release.parquet']}'"
    ).fetchall()
    assert served == [("build-1", "2026-10-26", why)]
    # Pushed again, the same move is the same file; and a move that is over doesn't name what is in use.
    assert name in releases.files(_event(tmp_path, action, said), tmp_path)
    assert list(releases.files(_event(tmp_path, action, said, in_use=False), tmp_path)) == [name]


@pytest.mark.parametrize(("action", "kinds"), [("hold", ["held"]), ("serve", [])])
def test_a_build_that_was_held_says_so_in_its_record(tmp_path, monkeypatch, action, kinds):
    notes = {"run_date": "2026-10-26", "verdicts": {}, "lake": "lake"}
    run = replace(_event(tmp_path, "serve", "", notes=notes, attached={}), kind="run")
    log = {
        "at": "2026-10-27T06:30:00+00:00",
        "action": action,
        "build_id": "build-1",
        "reason": "9 rows went",
    }
    (tmp_path / "serving_log.jsonl").write_text(json.dumps(log) + "\n")
    said = []
    monkeypatch.setattr(releases.quality, "record_build", lambda *a, **k: said.extend(a[8]))
    releases.files(run, tmp_path)
    assert [row["kind"] for row in said] == kinds


def test_a_rules_only_release_says_so_in_the_serving_log(tmp_path):
    notes = {"run_date": "2026-10-26", "verdicts": {"rules_only_override": "--allow-rules-only"}}
    files = releases.files(_event(tmp_path, "serve", "passed its tests", notes=notes), tmp_path)
    [(reason,)] = duckdb.sql(f"select reason from '{files['marts/release.parquet']}'").fetchall()
    assert reason == "build for 2026-10-26 [rules only, allowed by --allow-rules-only]"
