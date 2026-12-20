import errno
import types
from datetime import date

import pytest

from coffeedata.lake import LAKE_TABLES, SCHEMA_FILES, Lake, no_files


def test_empty_lake_is_queryable(lake):
    con = lake.connect()
    for table in lake.tables:
        assert con.execute(f"select count(*) from {lake.scan(table)}").fetchone()[0] == 0


def test_files_are_immutable(lake):
    row = {"run_date": date(2026, 10, 26), "batch_id": "b1", "roaster_id": "x.com", "status": "ok"}
    lake.write_partition("fetches", "2026-10-26", "b1", [row])
    with pytest.raises(FileExistsError):
        lake.write_partition("fetches", "2026-10-26", "b1", [row])
    assert (
        lake.write_partition("fetches", "2026-10-26", "b2", []) is None
    )  # nothing to write, nothing written


def test_remote_lake_reads_staging_and_remote(tmp_path, monkeypatch):
    monkeypatch.setenv("COFFEEDATA_STAGING", str(tmp_path / "staging"))
    lake = Lake("hf://datasets/someone/coffee")
    assert lake.remote and lake.root == tmp_path / "staging"
    assert lake.sources("shots") == [
        str(tmp_path / "staging/shots/*.parquet"),
        "hf://datasets/someone/coffee/shots/*.parquet",
    ]


def test_remote_table_without_a_folder_reads_from_staging(tmp_path, monkeypatch):
    # The first Cloud Run deploy crashed here: the dataset had shots/ but no bags/ yet, and Hugging Face answers a
    # listing of a missing folder with a 404 rather than DuckDB's "No files found".
    monkeypatch.setenv("COFFEEDATA_STAGING", str(tmp_path / "staging"))
    lake = Lake("hf://datasets/someone/coffee")
    real = Lake.connect

    def connect(self, *a, **k):
        con = real(Lake(str(tmp_path / "staging")), *a, **k)  # local DuckDB, no httpfs

        class Con:
            def execute(self, sql, *args):
                if "hf://" in sql:
                    raise OSError(
                        "HTTP Error: HTTP GET error listing 'https://huggingface.co/api/datasets/someone/coffee/"
                        "tree/main/bags' (HTTP 404 Not Found)"
                    )
                return con.execute(sql, *args)

        return Con()

    monkeypatch.setattr(Lake, "connect", connect)
    assert lake.latest("bags", "bag_id") == []
    assert not no_files(
        OSError("HTTP Error: HTTP GET error on 'https://huggingface.co/x' (HTTP 401 Unauthorized)")
    )


def test_publish_never_replaces_lake_files_but_replaces_marts(tmp_path, monkeypatch):
    remote = {
        "fetches/run_date=2026-10-26/batch=b1.parquet",
        "marts/dim_coffee.parquet",
        *(SCHEMA_FILES[t] for t in LAKE_TABLES),
    }
    commits = []

    class FakeApi:
        def __init__(self, token=None):
            pass

        def get_paths_info(self, repo_id, paths, repo_type):
            return [types.SimpleNamespace(path=p) for p in paths if p in remote]

        def create_commit(self, repo_id, repo_type, operations, commit_message):
            commits.append(sorted(op.path_in_repo for op in operations))

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeApi)
    monkeypatch.setenv("COFFEEDATA_STAGING", str(tmp_path / "staging"))
    lake = Lake("hf://datasets/someone/coffee")
    assert lake.publish("nothing staged") == 0 and commits == []  # schema files alone don't trigger a commit
    row = {"run_date": date(2026, 11, 2), "batch_id": "b2", "roaster_id": "x.com", "status": "ok"}
    lake.write_partition("fetches", "2026-11-02", "b2", [row])
    lake.write_partition("fetches", "2026-10-26", "b1", [row])  # already uploaded: skipped, not replaced
    (lake.root / "marts").mkdir()
    import duckdb

    lake.write_mart("dim_coffee", duckdb.connect(), "select 1 as x")
    assert lake.publish("test") == 2
    assert commits == [["fetches/run_date=2026-11-02/batch=b2.parquet", "marts/dim_coffee.parquet"]]
    assert lake.staged_files() == sorted(lake.root / SCHEMA_FILES[t] for t in LAKE_TABLES)  # staging cleared


def test_publish_skips_a_staged_mart_another_job_already_sent_and_removed(tmp_path, monkeypatch):
    """Concurrent jobs share one staging folder: a marts/ file listed for this commit may be gone by commit time.
    It isn't added (a missing file would fail the commit on every retry)."""
    commits = []
    lake = None

    class FakeApi:
        def __init__(self, token=None):
            pass

        def get_paths_info(self, repo_id, paths, repo_type):
            (lake.root / "marts" / "dim_coffee.parquet").unlink()  # the other job's publish, meanwhile
            return [
                types.SimpleNamespace(path=p) for p in paths if p in {SCHEMA_FILES[t] for t in LAKE_TABLES}
            ]

        def create_commit(self, repo_id, repo_type, operations, commit_message):
            commits.append(sorted(op.path_in_repo for op in operations))

    import duckdb
    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeApi)
    monkeypatch.setenv("COFFEEDATA_STAGING", str(tmp_path / "staging"))
    lake = Lake("hf://datasets/someone/coffee")
    row = {"run_date": date(2026, 11, 2), "batch_id": "b2", "roaster_id": "x.com", "status": "ok"}
    lake.write_partition("fetches", "2026-11-02", "b2", [row])
    (lake.root / "marts").mkdir()
    lake.write_mart("dim_coffee", duckdb.connect(), "select 1 as x")
    lake.publish("test")
    assert commits == [["fetches/run_date=2026-11-02/batch=b2.parquet"]]


def test_publish_replaces_a_stale_remote_schema_file(tmp_path, monkeypatch):
    # The dataset's snapshots schema file is from before payload_hash; ensure_schemas refreshed only staging's.
    import hashlib

    import pyarrow as pa
    import pyarrow.parquet as pq

    from coffeedata.lake import SCHEMAS

    monkeypatch.setenv("COFFEEDATA_STAGING", str(tmp_path / "staging"))
    lake = Lake("hf://datasets/someone/coffee")

    def schema_file(schema, name, **meta):
        pq.write_table(schema.with_metadata(meta).empty_table(), tmp_path / name)
        return (tmp_path / name).read_bytes()

    def info(path, data):
        return types.SimpleNamespace(path=path, blob_id="x", lfs={"sha256": hashlib.sha256(data).hexdigest()})

    remote = {SCHEMA_FILES[t]: (lake.root / SCHEMA_FILES[t]).read_bytes() for t in LAKE_TABLES}
    # Older: no payload_hash. Replaced.
    older = pa.schema([f for f in SCHEMAS["snapshots"] if f.name != "payload_hash"])
    remote[SCHEMA_FILES["snapshots"]] = schema_file(older, "s.parquet")
    # The same columns, other bytes (another pyarrow's created_by): left alone.
    remote[SCHEMA_FILES["fetches"]] = schema_file(SCHEMAS["fetches"], "f.parquet", writer="other")
    # Newer: a column this code doesn't know yet. Older code's file never replaces it.
    newer = SCHEMAS["builds"].append(pa.field("later", pa.string()))
    remote[SCHEMA_FILES["builds"]] = schema_file(newer, "b.parquet")
    commits = []

    class FakeApi:
        def __init__(self, token=None):
            pass

        def get_paths_info(self, repo_id, paths, repo_type):
            return [info(p, remote[p]) for p in paths if p in remote]

        def hf_hub_download(self, repo_id, filename, repo_type):
            (tmp_path / "dl.parquet").write_bytes(remote[filename])
            return str(tmp_path / "dl.parquet")

        def create_commit(self, repo_id, repo_type, operations, commit_message):
            commits.append(sorted(op.path_in_repo for op in operations))

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeApi)
    assert lake.publish("schemas") == 1
    assert commits == [[SCHEMA_FILES["snapshots"]]]  # the up-to-date and newer ones are left alone


def test_init_creates_private_dataset_with_card(tmp_path, monkeypatch):
    import huggingface_hub

    from coffeedata import cli

    calls = []

    class FakeApi:
        def __init__(self, token=None):
            pass

        def create_repo(self, repo_id, repo_type, private, exist_ok):
            calls.append(("create", repo_id, private))
            return f"https://huggingface.co/datasets/{repo_id}"

        def upload_file(self, path_or_fileobj, path_in_repo, repo_id, repo_type, commit_message):
            calls.append(("card", path_in_repo))

        def get_paths_info(self, repo_id, paths, repo_type):
            return []

        def create_commit(self, repo_id, repo_type, operations, commit_message):
            calls.append(("commit", len(operations)))

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeApi)
    monkeypatch.setenv("COFFEEDATA_LAKE", "hf://datasets/someone/coffee")
    monkeypatch.setenv("COFFEEDATA_STAGING", str(tmp_path / "staging"))
    cli.main(["init"])
    assert calls == [("create", "someone/coffee", True), ("card", "README.md"), ("commit", len(LAKE_TABLES))]


def test_bad_run_date_is_a_usage_error(capsys):
    from coffeedata import cli

    with pytest.raises(SystemExit) as e:
        cli.main(["ingest", "--run-date", "2026-13-40"])
    assert e.value.code == 2 and "not a YYYY-MM-DD date" in capsys.readouterr().err


def test_publish_retries_and_tolerates_a_commit_that_landed(tmp_path, monkeypatch):
    """A transient error is retried; a commit whose response was lost isn't re-sent or refused."""
    remote: set[str] = set()
    commits = []

    class FlakyApi:
        def __init__(self, token=None):
            pass

        def get_paths_info(self, repo_id, paths, repo_type):
            return [types.SimpleNamespace(path=p) for p in paths if p in remote]

        def create_commit(self, repo_id, repo_type, operations, commit_message):
            paths = [op.path_in_repo for op in operations]
            commits.append(paths)
            if len(commits) == 1:
                raise ConnectionError("reset by peer")  # nothing landed
            remote.update(paths)
            if len(commits) == 2:
                raise TimeoutError("response lost")  # landed, but the client never heard

    import huggingface_hub

    from coffeedata import lake as lake_mod

    monkeypatch.setattr(huggingface_hub, "HfApi", FlakyApi)
    monkeypatch.setattr(lake_mod.time, "sleep", lambda s: None)
    monkeypatch.setenv("COFFEEDATA_STAGING", str(tmp_path / "staging"))
    lake = Lake("hf://datasets/someone/coffee")
    row = {"run_date": date(2026, 11, 2), "batch_id": "b3", "roaster_id": "x.com", "status": "ok"}
    lake.write_partition("fetches", "2026-11-02", "b3", [row])
    assert lake.publish("test") == 0  # the third attempt finds the file already there
    assert len(commits) == 2 and "fetches/run_date=2026-11-02/batch=b3.parquet" in remote
    assert lake.staged_files() == sorted(lake.root / SCHEMA_FILES[t] for t in LAKE_TABLES)


def test_publish_keeps_staged_files_when_every_attempt_fails(tmp_path, monkeypatch):
    class DownApi:
        def __init__(self, token=None):
            pass

        def get_paths_info(self, repo_id, paths, repo_type):
            raise ConnectionError("down")

    import huggingface_hub

    from coffeedata import lake as lake_mod

    monkeypatch.setattr(huggingface_hub, "HfApi", DownApi)
    monkeypatch.setattr(lake_mod.time, "sleep", lambda s: None)
    monkeypatch.setenv("COFFEEDATA_STAGING", str(tmp_path / "staging"))
    lake = Lake("hf://datasets/someone/coffee")
    row = {"run_date": date(2026, 11, 2), "batch_id": "b4", "roaster_id": "x.com", "status": "ok"}
    lake.write_partition("fetches", "2026-11-02", "b4", [row])
    with pytest.raises(ConnectionError):
        lake.publish("test")
    assert lake.root / "fetches/run_date=2026-11-02/batch=b4.parquet" in lake.staged_files()


def test_photos_live_in_their_own_dataset_in_hf_image_layout(tmp_path, monkeypatch):
    import json
    from datetime import UTC, datetime

    import pyarrow.parquet as pq

    monkeypatch.setenv("COFFEEDATA_LAKE", str(tmp_path / "lake"))
    monkeypatch.setenv("COFFEEDATA_PHOTOS", str(tmp_path / "photos"))
    main, photos = Lake(), Lake.photos()
    assert not (main.root / "photos").exists()  # no photo table in the main lake, ever
    jpeg = b"\xff\xd8\xff\xe0fake-jpeg\xff\xd9"
    p = photos.write(
        "photos",
        "photos/p1.parquet",
        [
            {
                "photo_id": "p1",
                "user_id": "owner",
                "taken_at": datetime(2026, 10, 27, tzinfo=UTC),
                "image": {"bytes": jpeg, "path": "p1.jpg"},
                "media_type": "image/jpeg",
                "bytes": len(jpeg),
            }
        ],
    )
    assert p is not None
    t = pq.read_table(p)
    assert t.column("image")[0].as_py() == {"bytes": jpeg, "path": "p1.jpg"}
    features = json.loads(t.schema.metadata[b"huggingface"])["info"]["features"]
    assert features["image"] == {"_type": "Image"} and features["photo_id"]["dtype"] == "string"


def test_schema_file_from_before_a_new_column_is_refreshed(tmp_path, monkeypatch):
    import pyarrow.parquet as pq

    from coffeedata.lake import SCHEMAS

    monkeypatch.setenv("COFFEEDATA_LAKE", str(tmp_path / "lake"))
    p = Lake().root / SCHEMA_FILES["snapshots"]
    pq.write_table(
        SCHEMAS["snapshots"].remove(SCHEMAS["snapshots"].get_field_index("published_at")).empty_table(), p
    )
    con = Lake().connect()
    assert "published_at" in [
        d[0] for d in con.execute(f"describe select * from {Lake().scan('snapshots')}").fetchall()
    ]


def test_up_to_date_schema_files_are_left_alone(lake):
    p = lake.root / SCHEMA_FILES["snapshots"]  # has timestamp[s] columns, which Parquet stores as [ms]
    before = p.stat().st_mtime_ns, p.stat().st_ino
    Lake()
    assert (p.stat().st_mtime_ns, p.stat().st_ino) == before


def test_schema_refresh_uses_a_unique_temp_file(lake, monkeypatch):
    import tempfile as tf

    import pyarrow.parquet as pq

    from coffeedata.lake import SCHEMAS

    p = lake.root / SCHEMA_FILES["snapshots"]
    pq.write_table(SCHEMAS["snapshots"].remove(0).empty_table(), p)  # stale: a column short
    made = []
    real = tf.mkstemp
    monkeypatch.setattr(tf, "mkstemp", lambda **kw: made.append(kw) or real(**kw))
    Lake()
    assert made and made[0]["dir"] == p.parent and pq.read_schema(p).names == SCHEMAS["snapshots"].names
    assert not list(p.parent.glob("*.tmp"))
    assert p.stat().st_mode & 0o777 == 0o644  # readable like any other lake file, not mkstemp's 0600


def test_a_dropped_connection_at_a_jobs_first_lake_read_is_retried(monkeypatch):
    """Arm 2 crashed on its first hf:// read ("Could not connect to server", the NAT out of ports): the registry
    state and this run's done/tried reads retry a transient connection error, never a missing file or a bad query."""
    import duckdb

    from coffeedata import lake as lake_mod

    waits = []
    monkeypatch.setattr(lake_mod.time, "sleep", waits.append)
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise duckdb.IOException("IO Error: Could not connect to server: HEAD https://huggingface.co/x")
        return "rows"

    assert lake_mod.retry_transient(flaky) == "rows" and waits == list(lake_mod.RETRY_WAITS[:2])
    with pytest.raises(duckdb.BinderException):
        lake_mod.retry_transient(lambda: (_ for _ in ()).throw(duckdb.BinderException("no column x")))
    with pytest.raises(
        duckdb.IOException
    ):  # a table with no files yet is an answer, not a dropped connection
        lake_mod.retry_transient(
            lambda: (_ for _ in ()).throw(duckdb.IOException("No files found that match"))
        )
    always = lambda: (_ for _ in ()).throw(duckdb.IOException("Could not connect to server"))  # noqa: E731
    waits.clear()
    with pytest.raises(duckdb.IOException):
        lake_mod.retry_transient(always)
    assert waits == list(lake_mod.RETRY_WAITS)


class _FlakyConnection:
    """A DuckDB connection whose first query matching `needle` fails like a NAT out of ports."""

    def __init__(self, con, needle, failures):
        self.con, self.needle, self.failures = con, needle, failures

    def execute(self, q, *a):
        import duckdb

        if self.needle in q and self.failures:
            self.failures.pop()
            raise duckdb.IOException("IO Error: Could not connect to server: HEAD https://huggingface.co/x")
        return self.con.execute(q, *a)

    def __getattr__(self, name):
        return getattr(self.con, name)


def _flaky(monkeypatch, lk, needle, times=1):
    from coffeedata import lake as lake_mod

    waits: list[float] = []
    monkeypatch.setattr(lake_mod.time, "sleep", waits.append)
    failures = [1] * times
    connect = lk.connect
    monkeypatch.setattr(lk, "connect", lambda *a, **k: _FlakyConnection(connect(*a, **k), needle, failures))
    return waits, failures


def test_ingest_runs_known_bodies_scan_retries_a_dropped_connection(tmp_path, monkeypatch):
    """R3: the bodies scan right after the manifest's publish is a crawl's widest read; a dropped connection there
    is retried (2, 6, 18 s) like the job's other first reads."""
    from coffeedata import ingest

    lk = Lake(str(tmp_path / "lake"))
    waits, failures = _flaky(monkeypatch, lk, "select distinct body_hash from", times=2)
    out = ingest.run(lk, [], "2026-11-02", workers=1)
    assert out["roasters"] == 0 and failures == [] and waits == [2.0, 6.0]


def test_select_parked_done_query_retries_a_dropped_connection(tmp_path, monkeypatch):
    """R3: crawl-retry's first read (this run's done stores) is retried too, through the shared done/tried query."""
    from coffeedata import ingest, registry
    from coffeedata.models import Roaster

    lk = Lake(str(tmp_path / "lake"))
    ingest.save_parked(lk, "2026-11-02", "parked.example", {"page": 3, "items": []})
    state = registry.RoasterState(Roaster(roaster_id="parked.example", name="P", host="parked.example",
                                          platform="shopify"), "active", None)  # fmt: skip
    monkeypatch.setattr(registry, "current", lambda lake, **k: [state])
    waits, failures = _flaky(monkeypatch, lk, "status in ('ok', 'unavailable', 'crashed')")
    states, resume = ingest.select_parked(lk, "2026-11-02")
    assert [s.roaster.roaster_id for s in states] == ["parked.example"]
    assert resume["parked.example"]["page"] == 3
    assert failures == [] and waits == [2.0]


def test_latest_breaks_a_same_second_tie_by_file_name_not_read_order(lake):
    # Review S4: two records of one key in the same second (two app revisions during a deploy).
    from datetime import UTC, datetime

    at = datetime(2026, 11, 13, 7, tzinfo=UTC)
    for name, rating in (("r1__20261113T070000-b", 2), ("r1__20261113T070000-a", 5)):
        lake.write(
            "ratings", f"ratings/{name}.parquet", [{"rating_id": "r1", "rating": rating, "logged_at": at}]
        )
    for _ in range(5):
        (row,) = lake.latest("ratings", "rating_id")
        assert row["rating"] == 2 and "filename" not in row


STAGED_GONE = (
    'IO Error: Cannot open file "/mnt/staging/job_manifests/run_date=2026-12-14/'
    'attempt=20261214T151923-b314c6__running.parquet": No such file or directory'
)  # crawl-shopify-fp9jf's log, 2026-12-14 15:20 UTC


def test_a_staged_file_removed_mid_read_is_retried(monkeypatch):
    """crawl-shopify's 15:17 resume (2026-12-14) failed in _finished: another job's publish removed a staged
    job_manifests file between DuckDB's listing and its open. Read again, the folder is listed afresh."""
    import duckdb

    from coffeedata import lake as lake_mod

    waits = []
    monkeypatch.setattr(lake_mod.time, "sleep", waits.append)
    calls = []

    def racy():
        calls.append(1)
        if len(calls) == 1:
            raise duckdb.IOException(STAGED_GONE)
        return "rows"

    assert lake_mod.vanished(duckdb.IOException(STAGED_GONE))
    # removed after the open (gcsfuse's stale handle on the read), and the filesystem's own errors by type
    for gone in (
        duckdb.IOException('IO Error: Could not read from file "/mnt/staging/x.parquet": Stale file handle'),
        duckdb.IOException('IO Error: Cannot open file "/mnt/staging/x.parquet": Stale file handle'),
        FileNotFoundError(2, "No such file or directory", "/mnt/staging/x.parquet"),
        OSError(errno.ESTALE, "Stale file handle", "/mnt/staging/x.parquet"),
    ):
        assert lake_mod.vanished(gone), gone
    assert lake_mod.retry_transient(racy) == "rows" and waits == [lake_mod.RETRY_WAITS[0]]
    # a remote file that isn't there, or a local one missing for another reason, is an answer: never retried
    for msg in (
        'IO Error: Cannot open file "hf://datasets/o/r/job_manifests/x.parquet": No such file or directory',
        "IO Error: No such file or directory",  # names no file
        'IO Error: Could not read from file "hf://datasets/o/r/x.parquet": Stale file handle',
        'IO Error: Cannot open file "/mnt/staging/x.parquet": Permission denied',
    ):
        assert not lake_mod.vanished(duckdb.IOException(msg)), msg
        with pytest.raises(duckdb.IOException):
            lake_mod.retry_transient(lambda m=msg: (_ for _ in ()).throw(duckdb.IOException(m)))


def test_control_rows_survive_a_file_published_away_mid_read(tmp_path, monkeypatch):
    """The real read: control.rows through retry_transient, as _finished calls it, while a publish moves a file it
    listed from staging to the dataset (a second folder standing in for the hf:// glob) before DuckDB opens it. The
    retry lists both afresh and returns every attempt's row, the published one from the dataset."""
    import duckdb

    from coffeedata import control
    from coffeedata import lake as lake_mod

    monkeypatch.setattr(lake_mod.time, "sleep", lambda s: None)
    lake = Lake(str(tmp_path / "lake"))
    a = control.start(lake, "crawl", "2026-12-14", "shopify")
    b = control.start(lake, "crawl", "2026-12-14", "squarespace")
    remote = tmp_path / "remote"
    monkeypatch.setattr(
        lake, "sources", lambda t: [str(lake.root / lake_mod.GLOBS[t]), str(remote / lake_mod.GLOBS[t])]
    )
    real_connect, raced = lake.connect, []

    class Racy:
        def __init__(self, con):
            self.con = con

        def execute(self, q, *args):
            if not raced and "job_manifests" in q:
                raced.append(1)
                staged = next((lake.root / "job_manifests").rglob(f"attempt={a['attempt_id']}__*.parquet"))
                sent = remote / staged.relative_to(lake.root)
                sent.parent.mkdir(parents=True)
                staged.replace(sent)  # sent, then removed from staging: what Lake.publish does
                raise duckdb.IOException(STAGED_GONE)
            return self.con.execute(q, *args)

    monkeypatch.setattr(lake, "connect", lambda: Racy(real_connect()))
    got = lake_mod.retry_transient(control.rows, lake, "2026-12-14")
    assert raced and {r["attempt_id"] for r in got} == {a["attempt_id"], b["attempt_id"]}
    assert not list(
        (lake.root / "job_manifests").rglob(f"attempt={a['attempt_id']}__*")
    )  # only in the dataset
