"""How the private projects' raw files reach covenant, and what is left of a build (private_build.py). What each
project builds, and refuses, is in test_usage_dbt.py and test_importers.py."""

from datetime import timedelta
from pathlib import Path

import duckdb
import pytest
from covenant.lake.folder import Folder

from coffeedata import importers, private_build, usage_build
from coffeedata.lake import IMPORTER_TABLES, Lake

from .help_importers import MON, _two_weeks
from .help_usage_dbt import FIRST, _event, write_dataset, write_geo
from .lakehelp import needs_dbt

DATASET = "someone/a-private-name"


@pytest.fixture
def private_hub(tmp_path, monkeypatch):
    """A dataset of the Hub, as a folder of this machine."""

    class Hub(Folder):
        def home(self, dataset: str) -> Path:
            assert dataset == DATASET
            return tmp_path / "hub"

    monkeypatch.setattr(private_build, "HuggingFace", Hub)
    (tmp_path / "hub").mkdir()
    return tmp_path / "hub"


@needs_dbt
def test_a_stored_dataset_is_read_whole_and_leaves_no_raw_file_here(private_hub, tmp_path, monkeypatch):
    """A remote dataset gives the build its event files, and of those only the ones the glob names. The masked address
    is on this machine only while the build runs."""
    monkeypatch.setattr(usage_build, "ROOT", tmp_path.resolve())
    events = [_event(n, FIRST + timedelta(days=n % 3), 9, "page_view", "198.51.100.0/24") for n in range(9)]
    write_dataset(private_hub, events)
    write_geo(private_hub, tmp_path / "geo.lock")
    monkeypatch.setattr(
        usage_build,
        "fetcher",
        lambda root: lambda name, to: to.write_bytes((private_hub / name).read_bytes()),
    )
    log = tmp_path / "dbt.log"
    assert usage_build.build(f"hf://datasets/{DATASET}", lock_path=tmp_path / "geo.lock", log=log), (
        log.read_text()
    )
    with duckdb.connect(str(tmp_path / usage_build.DB), read_only=True) as con:
        assert con.execute("select count(*) from stg_usage_events").fetchall() == [(9,)]
    assert sorted(p.name for p in (tmp_path / "build").iterdir()) == ["geo", "usage.duckdb"]
    assert DATASET not in log.read_text()


@needs_dbt
def test_a_week_both_staged_and_stored_is_read_once(private_hub, tmp_path, monkeypatch):
    monkeypatch.setattr(importers, "ROOT", tmp_path.resolve())
    here = _two_weeks(tmp_path)
    (here.root / "raw").rename(private_hub / "raw")
    lake = Lake(f"hf://datasets/{DATASET}", staging=tmp_path / "staging", tables=IMPORTER_TABLES)
    monkeypatch.setattr(Lake, "remote_has", lambda self, table: True)
    staged = importers.path("cafe_imports", MON)
    (lake.root / staged).parent.mkdir(parents=True)
    (lake.root / staged).write_bytes((private_hub / staged).read_bytes())
    assert importers.build(lake), (tmp_path / importers.DBT_LOG).read_text()
    with duckdb.connect(str(tmp_path / importers.DB), read_only=True) as con:
        assert con.execute("select count(*) from importer_offers").fetchall() == [(16,)]
    assert not (tmp_path / importers.BUILDS).exists()


def test_a_dataset_that_cannot_be_read_is_never_named(tmp_path, monkeypatch, capfd):
    class Down(Folder):
        def state(self, dataset: str) -> tuple[bool, str]:
            (tmp_path / "home/files").mkdir(parents=True)  # as if some files had come
            raise ValueError(f"{dataset} has a file day=2026-09-07/batch=x.parquet")

    monkeypatch.setattr(private_build, "HuggingFace", Down)
    with pytest.raises(
        RuntimeError, match=r"^the private dataset's files could not be read \(ValueError\)$"
    ) as e:
        private_build.fetched(f"hf://datasets/{DATASET}", usage_build.EVENTS_GLOB, tmp_path / "home")
    assert e.value.__suppress_context__ and not (tmp_path / "home").exists()
    said = capfd.readouterr()
    assert DATASET not in said.out + said.err


def test_an_error_once_dbt_ran_goes_to_the_log_alone(tmp_path, monkeypatch, capfd):
    """covenant reads the database after dbt, and DuckDB's errors can quote a value."""

    def broken(project, home, **kw):
        (home / "builds/build-1/logs").mkdir(parents=True)
        print("canary on the console")
        raise duckdb.ConversionException("Could not convert string 'canary' to INT32")

    monkeypatch.setattr(private_build.run, "build", broken)
    given = private_build.Private(
        "dbt_usage", tmp_path / "x.duckdb", tmp_path / "x-build", {"usage_events": {}}
    )
    ended = private_build.build(given, target=tmp_path / "target", log=tmp_path / "x.log")
    assert ended == private_build.Ended(built=False, passed=False)
    said = capfd.readouterr()
    assert "canary" not in said.out + said.err
    assert "Could not convert string 'canary'" in (tmp_path / "x.log").read_text()
    assert not given.home.exists() and not given.db.exists()


@pytest.mark.parametrize("module", [importers, usage_build])
def test_covenants_folder_is_as_private_as_the_database(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module, "ROOT", tmp_path.resolve())
    monkeypatch.setenv("PUBLIC_EXPORT_URL", str(tmp_path / module.BUILDS))
    with pytest.raises(ValueError, match="inside a folder a public job uploads"):
        module.private_db()
    monkeypatch.delenv("PUBLIC_EXPORT_URL")
    (tmp_path / "build").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / module.BUILDS).symlink_to(tmp_path / "other", target_is_directory=True)
    with pytest.raises(ValueError, match="is a link"):
        module.private_db()
