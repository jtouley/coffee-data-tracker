"""The dbt models covenant generates from the contracts. covenant tests its own generator;
these hold what only this repository can say: the committed files are what it writes, and the types the contracts
promise are the ones DuckDB reads from the files the jobs write."""

import subprocess
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from coffeedata.lake import SCHEMAS

ROOT = Path(__file__).parent.parent
BASE = ROOT / "dbt/models/base"
# A file a build is handed is no table of the lake: tests/test_handed_files.py has dbt read each.
HANDED = {"chain_overrides", "keyword_filters", "owner_decisions", "roaster_list"}
TABLES = sorted({p.stem.removeprefix("base_") for p in BASE.glob("base_*.sql")} - HANDED)


PRIVATE = ["dbt_importers", "dbt_usage"]


@pytest.mark.parametrize("command", [("generate", "--check"), ("check",)], ids=["generated", "contracts"])
def test_the_generated_files_and_the_layers_hold(command):
    """`generate --check` names a file that was edited by hand, is stale, or that no contract makes. `check` names a
    contract that doesn't load, one that differs from lake.SCHEMAS, and a model that reads the lake outside the base
    layer. Of a test or macro that does, it only warns; here nothing but a base model may."""
    done = subprocess.run(["covenant", *command], cwd=ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0, f"run make contracts\n{done.stdout}{done.stderr}"
    assert "reads the lake past the contracts" not in done.stdout + done.stderr


@pytest.mark.parametrize("folder", PRIVATE)
@pytest.mark.parametrize("command", [("generate", "--check"), ("check",)], ids=["generated", "contracts"])
def test_the_private_projects_hold_too(command, folder):
    """Each is a covenant project of its own, with its raw table's contract held to lake.SCHEMAS. Its staging reads the
    raw files itself: a base model would store the masked address."""
    config = ["--config", f"{folder}/covenant.yaml"]
    done = subprocess.run(
        ["covenant", *config, *command], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, f"run make contracts\n{done.stdout}{done.stderr}"


@pytest.mark.parametrize("table", TABLES)
def test_each_contracted_type_is_what_duckdb_reads_from_the_lakes_parquet(table, tmp_path):
    """The data_type the base model enforces is what DuckDB reads from a Parquet file written with lake.SCHEMAS,
    nested types included, so the enforced dbt contract and the jobs that write the lake agree."""
    f = tmp_path / "t.parquet"
    pq.write_table(pa.Table.from_pylist([], schema=SCHEMAS[table]), f)
    read = {r[0]: r[1] for r in duckdb.sql(f"describe select * from read_parquet('{f}')").fetchall()}
    (model,) = yaml.safe_load((BASE / f"base_{table}.yml").read_text())["models"]
    promised = {c["name"]: str(duckdb.sqltype(c["data_type"])) for c in model["columns"]}
    assert promised == {name: str(duckdb.sqltype(kind)) for name, kind in read.items()}
