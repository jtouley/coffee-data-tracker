"""Shared test helpers, moved unchanged from test_flags.py so other test modules don't import a test module."""

import json

import duckdb

from coffeedata import decisions
from coffeedata.lake import Lake

from .lakehelp import build_rows


def _serve_snapshot(lake: Lake, build: str, doc: dict) -> None:
    lake.write("builds", f"builds/run_date=2026-10-19/build={build}.parquet",
               build_rows(build, "2026-10-19", {"kind": "snapshot", "unique_id": doc["snapshot_id"],
                          "checksum": decisions.digest(doc), "payload": json.dumps(doc, sort_keys=True)}))  # fmt: skip
    (lake.root / "marts").mkdir(exist_ok=True)
    duckdb.connect().execute(
        f"copy (select '{build}' as build_id, date '2026-10-19' as run_date) to '{lake.root}/marts/release.parquet'"
    )
