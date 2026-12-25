"""The admin's local copies of the lake's log tables (admin/lakecopy.py), against a stand-in for the Hub."""

import shutil
from datetime import UTC, date, datetime
from types import SimpleNamespace

import httpx
import pytest
from huggingface_hub.errors import RemoteEntryNotFoundError
from huggingface_hub.hf_api import RepoFile

from admin import lakecopy, queries
from admin.lakecopy import CopiedLake
from coffeedata.lake import Lake, no_files

W1, W2 = "2026-12-14", "2026-12-21"


def _fetch(week: str, roaster: str, status: str) -> dict:
    at = datetime.combine(date.fromisoformat(week), datetime.min.time(), UTC)
    return {
        "batch_id": f"{week}-{roaster}",
        "run_date": date.fromisoformat(week),
        "roaster_id": roaster,
        "status": status,
        "fetched_at": at,
    }


class Hub:
    """Lists and serves the files of a local lake folder, counting what is asked for."""

    def __init__(self, root):
        self.root, self.listed, self.got, self.answers = root, [], [], []

    def list_repo_tree(self, repo, folder, *, repo_type, revision, recursive):
        assert (repo, repo_type, revision, recursive) == ("o/lake", "dataset", "main", True)
        self.listed.append(folder)
        if not (self.root / folder).exists():
            gone = httpx.Response(404, request=httpx.Request("GET", "https://hub.example"))
            raise RemoteEntryNotFoundError("404", response=gone)
        for p in sorted((self.root / folder).rglob("*.parquet")):
            b = p.read_bytes()
            yield RepoFile(path=str(p.relative_to(self.root)), size=len(b), oid=f"{hash(b) & 0xFFFFFFFF:x}")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/resolve/main/")[1]
        self.got.append(path)
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return httpx.Response(200, content=(self.root / path).read_bytes())


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    source = Lake(str(tmp_path / "hub"))
    source.write_partition("fetches", W1, "a", [_fetch(W1, "x.com", "error"), _fetch(W1, "y.com", "ok")])
    source.write_partition("fetches", W2, "b", [_fetch(W2, "x.com", "error"), _fetch(W2, "y.com", "ok")])
    hub = Hub(source.root)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(lakecopy.time, "monotonic", lambda: clock.now)
    lake = CopiedLake("hf://datasets/o/lake", tmp_path / "copies")
    lake.api, lake.http = hub, httpx.Client(transport=httpx.MockTransport(hub))
    monkeypatch.setattr(
        CopiedLake, "connect", lambda self: __import__("duckdb").connect()
    )  # no httpfs, no network
    return SimpleNamespace(source=source, hub=hub, clock=clock, lake=lake)


def _data(got):
    return [p for p in got if "schema" not in p]


def test_a_weeks_read_copies_that_week_once_and_names_copy_nothing(world):
    con = world.lake.connect()
    assert queries.weeks(world.lake, con) == [W2, W1]
    assert world.hub.got == []
    for _ in range(2):
        rows = con.execute(
            f"select roaster_id from {world.lake.scan_week('fetches', W2)} order by 1"
        ).fetchall()
        assert rows == [("x.com",), ("y.com",)]
    assert _data(world.hub.got) == [f"fetches/run_date={W2}/batch=b.parquet"]


def test_the_pages_reads_are_the_same_through_copies_as_in_place(world):
    con = world.lake.connect()
    for read in (queries.weeks, queries.builds, queries.failure_trend):
        assert read(world.lake, con) == read(world.source, con)
    for read in (queries.week, queries.failures, queries.failing_streaks):
        assert read(world.lake, con, W2) == read(world.source, con, W2)
    assert [r["roaster_id"] for r in queries.failing_streaks(world.lake, con, W2)] == ["x.com"]


def test_new_replaced_and_removed_files_are_seen_after_the_listing_expires(world):
    con, table = world.lake.connect(), "fetches"
    count = lambda: con.execute(f"select count(*) from {world.lake.scan(table)}").fetchone()[0]  # noqa: E731
    assert count() == 4
    world.source.write_partition(table, W2, "c", [_fetch(W2, "z.com", "ok")])
    assert count() == 4
    world.clock.now += lakecopy.LISTED_S + 1
    world.hub.got.clear()
    assert count() == 5
    assert world.hub.got == [f"fetches/run_date={W2}/batch=c.parquet"]
    (world.source.root / f"fetches/run_date={W2}/batch=c.parquet").unlink()
    old, new = (
        world.source.root / f"fetches/run_date={w}/batch={b}.parquet" for w, b in ((W1, "a"), (W2, "b"))
    )
    shutil.copy(old, new)  # a file whose content changed under the same name
    world.clock.now += lakecopy.LISTED_S + 1
    assert count() == 4
    assert con.execute(f"select distinct run_date::varchar from {world.lake.scan(table)}").fetchall() == [
        (W1,)
    ]


def test_a_week_or_table_with_no_files_reads_as_none(world):
    con = world.lake.connect()
    assert con.execute(
        f"select count(*) from {world.lake.scan_week('fetches', '2020-01-06')}"
    ).fetchone() == (0,)
    shutil.rmtree(world.source.root / "serving_log")
    assert world.lake.sources("serving_log") == [
        "hf://datasets/o/lake/serving_log/*.parquet"
    ]  # fails as before


def test_a_failed_download_is_tried_again_then_named_without_its_signed_address(world):
    world.hub.answers = [httpx.ConnectError("reset")]
    assert world.lake.sources("fetches")
    world.source.write_partition("fetches", W2, "d", [_fetch(W2, "z.com", "ok")])
    world.clock.now += lakecopy.LISTED_S + 1
    for answers in (
        [httpx.Response(503)] * 2,
        [httpx.Response(200, content=b"cut")] * 2,
        [httpx.Response(403)],
    ):
        world.hub.answers = list(answers)
        with pytest.raises(OSError, match=r"couldn't copy fetches/.*batch=d\.parquet") as e:
            world.lake.sources("fetches")
        assert "http" not in str(e.value).replace("HTTP", "")
        assert world.hub.answers == []
    assert not list(world.lake.folder.rglob("*batch=d*"))  # no part of a cut-off file is ever read
    assert any("batch=d" in p for p in world.lake.sources("fetches"))


def test_other_tables_are_read_in_place(world):
    assert world.lake.sources("prefilter_samples")[0].startswith("hf://datasets/o/lake/")


def test_a_local_weeks_scan_has_every_column_and_no_other_week(world):
    con = world.lake.connect()
    scan = world.source.scan_week("fetches", W2)
    assert con.execute(f"select distinct run_date::varchar from {scan}").fetchall() == [(W2,)]
    assert (
        con.execute(f"describe select * from {scan}").fetchall()
        == con.execute(f"describe select * from {world.source.scan('fetches')}").fetchall()
    )
    with pytest.raises(Exception) as e:
        con.execute(f"select * from {world.source.scan_week('fetches', '2020-01-06')}")
    assert no_files(e.value)
    with pytest.raises(ValueError, match="isoformat"):
        world.source.scan_week("fetches", "2026-12-21' --")


def test_the_admin_copies_only_a_remote_lake(tmp_path):
    assert isinstance(lakecopy.open_lake("hf://datasets/o/lake", tmp_path), CopiedLake)
    local = lakecopy.open_lake(str(tmp_path), tmp_path / "copies")
    assert type(local) is Lake and local.read_only
