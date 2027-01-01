"""Fixture lake rows are rows a writer would write: every Lake.write during the tests is checked against its table's
required columns (conftest's pytest_configure), in seconds, not only by a dbt build's not_null tests."""

from datetime import UTC, date, datetime

import pytest

from coffeedata import quality
from coffeedata.lake import Lake

from .lakehelp import FIXTURE_ENV, MissingRequired, build_rows, required_columns

ROW = {
    "run_date": date(2026, 10, 19),
    "batch_id": "b1",
    "roaster_id": "r.example",
    "fetched_at": datetime(2026, 10, 19, 7, tzinfo=UTC),
    "status": "ok",
}


def test_a_fixture_row_without_a_required_column_fails_at_the_write(lake):
    assert {"run_date", "batch_id", "roaster_id"} <= required_columns("fetches")
    lake.write("fetches", "fetches/run_date=2026-10-19/batch=b1.parquet", [ROW])
    for missing in ("run_date", "roaster_id"):
        with pytest.raises(MissingRequired, match=missing):
            lake.write(
                "fetches", f"fetches/run_date=2026-10-19/batch=no-{missing}.parquet", [ROW | {missing: None}]
            )
    # Any Lake a test opens is checked, not only the `lake` fixture's
    with pytest.raises(MissingRequired, match="roaster_id"):
        Lake(str(lake.root)).write_partition(
            "fetches", "2026-10-19", "b2", [{k: ROW[k] for k in ROW if k != "roaster_id"}]
        )


@pytest.fixture(scope="module")
def module_scoped_write(tmp_path_factory) -> Exception | None:
    """A module-scoped fixture's write, set up before any function-scoped fixture: what it raised, if anything."""
    lake = Lake(str(tmp_path_factory.mktemp("module") / "lake"))
    try:
        lake.write("builds", "builds/run_date=2026-10-19/build=b.parquet", [{"build_id": "b"}])
    except MissingRequired as e:
        return e
    return None


def test_a_wider_scoped_fixtures_write_is_checked_too(module_scoped_write):
    assert isinstance(module_scoped_write, MissingRequired)


def test_a_refused_write_raises_lake_writes_own_error_first(lake):
    """The column check runs only on a write Lake.write would make: a path outside the lake or an existing file
    raises its own error, whatever the row."""
    with pytest.raises(ValueError, match="escapes"):
        lake.write("shots", "shots/../../outside.parquet", [{"shot_id": "x"}])
    lake.write("fetches", "fetches/run_date=2026-10-19/batch=b1.parquet", [ROW])
    with pytest.raises(FileExistsError):
        lake.write("fetches", "fetches/run_date=2026-10-19/batch=b1.parquet", [{"batch_id": "b1"}])


def test_build_rows_set_every_column_the_writer_does_and_the_same_on_every_machine(lake):
    """lakehelp.build_rows is the writer's own row (quality.build_base), so every builds column the contract requires
    is set; in a fixed environment, at a fixed time (the run date's midnight), so it never depends on when or where
    the tests run."""
    (row,) = build_rows("b1", "2026-10-19", {"kind": "build", "unique_id": "build", "status": "pass"})
    assert set(quality.build_base("b1", "2026-10-19", row["built_at"], FIXTURE_ENV)) <= set(row)
    assert row["run_date"] == date(2026, 10, 19)
    assert row["built_at"] == datetime(2026, 10, 19, tzinfo=UTC)
    assert row["git_sha"] == "fixture" and row["ci_run_url"] is None
    assert required_columns("builds") <= {k for k, v in row.items() if v is not None}
    assert build_rows("b1", "2026-10-19", {"kind": "build", "unique_id": "build"}) == build_rows(
        "b1", "2026-10-19", {"kind": "build", "unique_id": "build"}
    )
    lake.write("builds", "builds/run_date=2026-10-19/build=b1.parquet", [row])


def test_a_snapshot_row_added_to_a_build_never_makes_it_the_newest(tmp_path):
    """The admin's served build B1 gets its snapshot row after both builds are recorded (chains_published): the builds
    stay in the order they ran."""
    from .test_admin import B1, B2, build_lake
    from .test_admin_actions import chains_published

    lake = build_lake(tmp_path / "lake")
    assert [b for b, _, _ in quality.builds(lake)] == [B1, B2]
    chains_published(lake.root)
    assert [b for b, _, _ in quality.builds(lake)] == [B1, B2]
