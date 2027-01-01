"""The admin's local copies of the lake's log tables (admin/lakecopy.py), against a stand-in for the Hub."""

import asyncio
import hashlib
import shutil
import threading
import time
from datetime import UTC, date, datetime
from types import SimpleNamespace

import duckdb
import httpx
import pytest

from admin import lakecopy, queries
from admin.lakecopy import CopiedLake, CopyError
from admin.main import Reader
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
    """Lists (two files a page) and serves the files of a local lake folder, counting what is asked for. `answers`
    are given first to downloads, `lists` to listings: a response, or an error to raise."""

    def __init__(self, root):
        self.root, self.got, self.answers, self.lists, self.hold = root, [], [], [], None

    def tree(self, request: httpx.Request) -> httpx.Response:
        folder = self.root / request.url.path.split("/tree/main/")[1]
        if not folder.exists():
            return httpx.Response(404)
        at = int(request.url.params.get("cursor") or 0)
        files = sorted(folder.rglob("*.parquet"))
        rows = [{"type": "directory", "path": "d", "oid": "0", "size": 0}]
        for p in files[at : at + 2]:
            b = p.read_bytes()
            rows.append({"type": "file", "path": str(p.relative_to(self.root)), "size": len(b),
                         "oid": hashlib.sha1(b).hexdigest()})  # fmt: skip
        more = (
            {"link": f'<{request.url.copy_merge_params({"cursor": at + 2})}>; rel="next"'}
            if files[at + 2 :]
            else {}
        )
        return httpx.Response(200, json=rows, headers=more)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        listing = "/tree/" in request.url.path
        path = request.url.path.split("/resolve/main/")[-1]
        if not listing:
            self.got.append(path)
            if self.hold:
                self.hold.wait(10)
        given = self.lists if listing else self.answers
        if given:
            answer = given.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if listing:
            return self.tree(request)
        file = self.root / path
        return httpx.Response(200, content=file.read_bytes()) if file.exists() else httpx.Response(404)


@pytest.fixture
def lake_copy(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setattr(lakecopy, "WAITS", (0.0, 0.0))
    source = Lake(str(tmp_path / "hub"))
    source.write_partition("fetches", W1, "a", [_fetch(W1, "x.com", "error"), _fetch(W1, "y.com", "ok")])
    source.write_partition("fetches", W2, "b", [_fetch(W2, "x.com", "error"), _fetch(W2, "y.com", "ok")])
    hub = Hub(source.root)
    lake = CopiedLake("hf://datasets/o/lake", tmp_path / "copies")
    lake.http = httpx.Client(transport=httpx.MockTransport(hub))
    monkeypatch.setattr(CopiedLake, "connect", lambda self: duckdb.connect())  # no httpfs, no network
    return SimpleNamespace(source=source, hub=hub, lake=lake, expire=lake._listed.clear)


def _data(got):
    return [p for p in got if "schema" not in p]


def test_a_weeks_read_copies_that_week_once_and_names_copy_nothing(lake_copy):
    con = lake_copy.lake.connect()
    assert queries.weeks(lake_copy.lake, con) == [W2, W1]
    assert lake_copy.hub.got == []
    for _ in range(2):
        rows = con.execute(
            f"select roaster_id from {lake_copy.lake.scan_week('fetches', W2)} order by 1"
        ).fetchall()
        assert rows == [("x.com",), ("y.com",)]
    assert _data(lake_copy.hub.got) == [f"fetches/run_date={W2}/batch=b.parquet"]


def test_the_pages_reads_are_the_same_through_copies_as_in_place(lake_copy):
    con = lake_copy.lake.connect()
    for read in (queries.weeks, queries.builds, queries.failure_trend):
        assert read(lake_copy.lake, con) == read(lake_copy.source, con)
    for read in (queries.week, queries.failures, queries.failing_streaks):
        assert read(lake_copy.lake, con, W2) == read(lake_copy.source, con, W2)
    assert [r["roaster_id"] for r in queries.failing_streaks(lake_copy.lake, con, W2)] == ["x.com"]


def test_new_replaced_and_removed_files_are_seen_after_the_listing_expires(lake_copy):
    con, table = lake_copy.lake.connect(), "fetches"
    count = lambda: con.execute(f"select count(*) from {lake_copy.lake.scan(table)}").fetchone()[0]  # noqa: E731
    assert count() == 4
    lake_copy.source.write_partition(table, W2, "c", [_fetch(W2, "z.com", "ok")])
    assert count() == 4
    lake_copy.expire()
    lake_copy.hub.got.clear()
    assert count() == 5
    assert lake_copy.hub.got == [f"fetches/run_date={W2}/batch=c.parquet"]
    (lake_copy.source.root / f"fetches/run_date={W2}/batch=c.parquet").unlink()
    old, new = (
        lake_copy.source.root / f"fetches/run_date={w}/batch={b}.parquet" for w, b in ((W1, "a"), (W2, "b"))
    )
    shutil.copy(old, new)  # a file whose content changed under the same name
    lake_copy.expire()
    assert count() == 4
    assert con.execute(f"select distinct run_date::varchar from {lake_copy.lake.scan(table)}").fetchall() == [
        (W1,)
    ]


def test_a_week_or_table_with_no_files_reads_as_none(lake_copy):
    con = lake_copy.lake.connect()
    assert con.execute(
        f"select count(*) from {lake_copy.lake.scan_week('fetches', '2020-01-06')}"
    ).fetchone() == (0,)
    shutil.rmtree(lake_copy.source.root / "serving_log")
    assert lake_copy.lake.sources("serving_log") == [
        "hf://datasets/o/lake/serving_log/*.parquet"
    ]  # fails as before


def test_a_refused_file_or_listing_is_tried_again_then_named_without_an_address(lake_copy):
    lake_copy.hub.lists = [httpx.Response(429, headers={"retry-after": "0"}), httpx.ReadTimeout("slow")]
    lake_copy.hub.answers = [
        httpx.ConnectError("reset"),
        httpx.Response(429),
    ]  # both may meet one file: it has three tries
    assert lake_copy.lake.sources("fetches")
    lake_copy.source.write_partition("fetches", W2, "d", [_fetch(W2, "z.com", "ok")])
    lake_copy.expire()
    for answers in ([httpx.Response(503)] * 3, [httpx.Response(200, content=b"cut")], [httpx.Response(403)]):
        lake_copy.hub.answers = list(answers)
        with pytest.raises(CopyError, match=r"couldn't read fetches/.*batch=d\.parquet") as e:
            lake_copy.lake.sources("fetches")
        assert "://" not in str(e.value) and lake_copy.hub.answers == []
    assert not list(lake_copy.lake.folder.rglob("*.part"))  # no part of a cut-off file is ever read
    assert any("batch=d" in p for p in lake_copy.lake.sources("fetches"))
    lake_copy.expire()
    lake_copy.hub.lists = [httpx.Response(500)] * 3
    with pytest.raises(CopyError, match="couldn't read the list of fetches: the Hub answered 500"):
        lake_copy.lake.names("fetches", None)


def test_a_file_removed_since_its_listing_is_an_error_not_an_empty_week(lake_copy):
    assert queries.weeks(lake_copy.lake, None) == [W2, W1]
    (lake_copy.source.root / f"fetches/run_date={W2}/batch=b.parquet").unlink()
    with pytest.raises(CopyError) as e:
        queries._empty_ok(lambda: lake_copy.lake.scan_week("fetches", W2), [])
    assert not no_files(e.value)
    assert "batch=b" not in lake_copy.lake.scan_week("fetches", W2)  # listed again


def test_a_listings_next_page_off_the_hub_is_refused(lake_copy):
    lake_copy.hub.lists = [
        httpx.Response(200, json=[], headers={"link": '<https://elsewhere.example/x>; rel="next"'})
    ]
    with pytest.raises(CopyError, match="isn't on the Hub"):
        lake_copy.lake.names("fetches", None)


def test_a_read_out_of_time_frees_its_thread_and_the_week_list_never_waits_for_a_copy(lake_copy, monkeypatch):
    lake_copy.hub.hold = threading.Event()  # the Hub answers no download until it is set
    started = time.monotonic()
    token = lakecopy.DEADLINE.set(started + 0.3)
    try:
        with pytest.raises(CopyError, match="still to be copied"):
            lake_copy.lake.sources("fetches")
        monkeypatch.setattr(lakecopy, "READ_S", 5.0)
        lakecopy.DEADLINE.set(None)
        slow = threading.Thread(target=lake_copy.lake.sources, args=("fetches",))
        slow.start()
        while not lake_copy.lake._copying["fetches"].locked():
            time.sleep(0.01)
        assert queries.weeks(lake_copy.lake, None) == [W2, W1]  # while the copy holds its lock
        lakecopy.DEADLINE.set(time.monotonic() + 0.1)
        with pytest.raises(CopyError, match="still copying"):
            lake_copy.lake.sources("fetches")
        assert time.monotonic() - started < 4
    finally:
        lakecopy.DEADLINE.reset(token)
        lake_copy.hub.hold.set()
    slow.join(10)
    con = lake_copy.lake.connect()  # both reads' downloads finished at once: each file is whole
    assert con.execute(f"select count(*) from {lake_copy.lake.scan('fetches')}").fetchone() == (4,)


def test_no_request_or_wait_outlives_the_reads_deadline(lake_copy, monkeypatch):
    monkeypatch.setattr(lakecopy, "WAITS", (30.0, 30.0))
    asked = []
    get = lake_copy.lake.http.get
    monkeypatch.setattr(lake_copy.lake.http, "get", lambda url, timeout: asked.append(timeout) or get(url))
    lake_copy.hub.lists = [httpx.Response(503)] * 3
    started = time.monotonic()
    token = lakecopy.DEADLINE.set(started + 0.3)
    try:
        with pytest.raises(CopyError, match="the Hub answered 503"):
            lake_copy.lake.names("fetches", None)
    finally:
        lakecopy.DEADLINE.reset(token)
    assert time.monotonic() - started < 2
    assert len(asked) == 1 and asked[0] <= 0.3


def test_the_page_parts_deadline_reaches_the_reading_thread(tmp_path):
    seen = []
    reader = Reader(Lake(str(tmp_path / "lake")), timeout_s=7.0)
    asyncio.run(reader.run(lambda _lake, _con: seen.append(lakecopy.DEADLINE.get() - time.monotonic())))
    assert 5 < seen[0] <= 7


def test_other_tables_are_read_in_place(lake_copy):
    assert lake_copy.lake.sources("prefilter_samples")[0].startswith("hf://datasets/o/lake/")


def test_a_local_weeks_scan_has_every_column_and_no_other_week(lake_copy):
    con = lake_copy.lake.connect()
    scan = lake_copy.source.scan_week("fetches", W2)
    assert con.execute(f"select distinct run_date::varchar from {scan}").fetchall() == [(W2,)]
    assert (
        con.execute(f"describe select * from {scan}").fetchall()
        == con.execute(f"describe select * from {lake_copy.source.scan('fetches')}").fetchall()
    )
    with pytest.raises(Exception) as e:
        con.execute(f"select * from {lake_copy.source.scan_week('fetches', '2020-01-06')}")
    assert no_files(e.value)
    with pytest.raises(ValueError, match="isoformat"):
        lake_copy.source.scan_week("fetches", "2026-12-21' --")


def test_the_admin_copies_only_a_remote_lake(tmp_path):
    assert isinstance(lakecopy.open_lake("hf://datasets/o/lake", tmp_path), CopiedLake)
    local = lakecopy.open_lake(str(tmp_path), tmp_path / "copies")
    assert type(local) is Lake and local.read_only
