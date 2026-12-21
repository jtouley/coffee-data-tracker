"""Shared test helpers, moved unchanged from test_dbt.py so other test modules don't import a test module."""

import json
import os
import subprocess
from pathlib import Path

import duckdb

ROOT = Path(__file__).parent.parent


FIX = Path(__file__).parent / "fixtures"


# Every model of the private importers project, which only its own database file may hold.
PRIVATE_MODELS = {p.stem for p in (ROOT / "dbt_importers/models").rglob("*") if p.suffix in (".sql", ".py")}


def run_dbt(lake, tmp_path, *args, **extra_vars):
    return subprocess.run(
        [
            "dbt",
            *args,
            "--project-dir",
            "dbt",
            "--profiles-dir",
            "dbt",
            "--vars",
            json.dumps({"lake_roots": [str(lake.root)], "config_dir": str(FIX)} | extra_vars),
            "--target-path",
            str(tmp_path / "target"),
            "--log-path",
            str(tmp_path / "logs"),
        ],
        cwd=ROOT,
        env=os.environ | {"COFFEEDATA_DB": str(tmp_path / "coffee.duckdb")},
        capture_output=True,
        text=True,
    )


def build(lake, tmp_path, check=True, **extra_vars):
    db = tmp_path / "coffee.duckdb"
    if db.exists():
        db.unlink()
    # Like the weekly build, without dbt's unit tests: test_dbt_unit_tests runs those.
    r = run_dbt(lake, tmp_path, "build", "--exclude", "resource_type:unit_test", **extra_vars)
    if not check:
        return r
    assert r.returncode == 0, r.stdout[-4000:]
    con = duckdb.connect(str(db), read_only=True)
    # The main build's database (what the release, the site, the exports and the MCP server read) never holds a table
    # of the private importers project (dbt_importers/).
    built = {t for (t,) in con.execute("select table_name from information_schema.tables").fetchall()}
    assert not built & PRIVATE_MODELS, built & PRIVATE_MODELS
    assert not any("importer" in t or "royal" in t for t in built), built
    return con
