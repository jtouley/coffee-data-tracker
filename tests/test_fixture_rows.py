"""Fixture lake rows are rows a writer would write: every write a test makes is checked against its table's required
columns (conftest's _rows_have_required_columns), in seconds, not only by a dbt build's not_null tests."""

from datetime import date

import pytest

from coffeedata import quality
from coffeedata.lake import Lake

from .lakehelp import MissingRequired, build_rows, required_columns


def test_a_fixture_row_without_a_required_column_fails_at_the_write(lake):
    row = {"run_date": date(2026, 10, 19), "batch_id": "b1", "roaster_id": "r.example", "status": "ok"}
    assert {"run_date", "batch_id", "roaster_id"} <= required_columns("fetches")
    lake.write("fetches", "fetches/run_date=2026-10-19/batch=b1.parquet", [row])
    for missing in ("run_date", "roaster_id"):
        with pytest.raises(MissingRequired, match=missing):
            lake.write(
                "fetches", f"fetches/run_date=2026-10-19/batch=no-{missing}.parquet", [row | {missing: None}]
            )
    # Any Lake a test opens is checked, not only the `lake` fixture's
    with pytest.raises(MissingRequired, match="roaster_id"):
        Lake(str(lake.root)).write_partition(
            "fetches", "2026-10-19", "b2", [{k: row[k] for k in row if k != "roaster_id"}]
        )


def test_build_rows_set_every_column_the_writer_does(lake):
    """lakehelp.build_rows is the writer's own row (quality.build_base): the same columns, so every builds column the
    contract requires is set."""
    (row,) = build_rows("b1", "2026-10-19", {"kind": "build", "unique_id": "build", "status": "pass"})
    assert set(quality.build_base("b1", "2026-10-19")) <= set(row)
    assert row["run_date"] == date(2026, 10, 19)
    set_ = {k for k, v in row.items() if v is not None}
    assert required_columns("builds") <= set_
    assert {"build_id", "built_at", "run_date", "kind", "unique_id"} <= set_
    lake.write("builds", "builds/run_date=2026-10-19/build=b1.parquet", [row])
