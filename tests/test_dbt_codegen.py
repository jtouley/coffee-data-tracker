"""The dbt models generated from the internal contracts (coffeedata.dbt_codegen): the committed files are exactly what
the generator writes (the drift guard CI runs), every raw table dbt reads has a contract and a base model, and the
types and tests the generator derives are the contract's."""

import re
import subprocess
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from coffeedata import dbt_codegen, raw_contracts
from coffeedata.lake import SCHEMAS

ROOT = Path(__file__).parent.parent
_LAKE = re.compile(r"""\blake\(\s*['"](\w+)['"]\s*\)""")


def test_the_committed_files_are_what_the_generator_writes():
    """The drift guard: a hand edit, or a contract change without `make contracts`, fails here."""
    assert dbt_codegen.stale() == [], "run make contracts"


def test_a_stale_or_stray_file_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(dbt_codegen, "BASE", tmp_path / "base")
    dbt_codegen.write()
    assert dbt_codegen.stale() == []
    edited = tmp_path / "base" / "base_fetches.sql"
    edited.write_text(edited.read_text().replace("    status,\n", ""))  # a hand edit
    (tmp_path / "base" / "base_old.sql").write_text("select 1\n")  # a file no contract makes
    (tmp_path / "base" / "sub").mkdir()
    (tmp_path / "base" / "sub" / "hand_written.sql").write_text("select 1\n")  # also in a subfolder
    monkeypatch.setattr(dbt_codegen, "ROOT", tmp_path)
    assert dbt_codegen.stale() == ["base/base_fetches.sql", "base/base_old.sql", "base/sub/hand_written.sql"]
    with pytest.raises(SystemExit, match="stale generated dbt files"):
        dbt_codegen.main(["--check"])
    dbt_codegen.write()  # writing removes the stray file and restores the edited one
    assert dbt_codegen.stale() == []


def test_a_contract_change_changes_the_generated_files(monkeypatch):
    """A new contracted column reaches the base model's select and its properties, with its type and tests."""
    real = raw_contracts.load

    def load(name):
        doc = real(name)
        if name == "raw":
            fetches = next(o for o in doc["schema"] if o["name"] == "fetches")
            fetches["properties"].append({"name": "region", "logicalType": "string", "physicalType": "string",
                                          "required": True, "description": "Where.",
                                          "enum": [{"value": "us"}, {"value": "eu"}]})  # fmt: skip
        return doc

    monkeypatch.setattr(raw_contracts, "load", load)
    assert "    region\nfrom {{ lake('fetches') }}" in dbt_codegen.base_sql("fetches")
    col = dbt_codegen.base_model("fetches")["columns"][-1]
    assert col == {"name": "region", "data_type": "varchar", "description": "Where.",
                   "data_tests": ["not_null", {"accepted_values": {"arguments": {"values": ["us", "eu"]}}}]}  # fmt: skip
    assert "dbt/models/base/base_fetches.sql" in dbt_codegen.stale()


def test_every_raw_table_dbt_reads_has_a_contract_and_a_base_model():
    read = set()
    tracked = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "dbt"],
                             cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()  # fmt: skip
    for p in map(ROOT.joinpath, tracked):  # dbt sources only: not dbt/target or dbt_packages
        if p.suffix in (".sql", ".py", ".yml") and p.name != "lake.sql" and p.is_file():
            read |= set(_LAKE.findall(p.read_text()))
    assert read <= set(dbt_codegen.TABLES), sorted(read - set(dbt_codegen.TABLES))
    for t in dbt_codegen.TABLES:
        name, _, obj = dbt_codegen.contract_of(t)
        assert t in raw_contracts.CONTRACTS[name]["tables"]
        assert (ROOT / "dbt/models/base" / f"base_{t}.sql").is_file()


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", t.replace('"', "")).lower()


@pytest.mark.parametrize("table", dbt_codegen.TABLES)
def test_each_contracted_type_is_what_duckdb_reads_from_the_lakes_parquet(table, tmp_path):
    """The data_type the base model enforces is what DuckDB reads from a Parquet file written with lake.SCHEMAS,
    nested types included, so the enforced dbt contract and the contract's columns agree."""
    f = tmp_path / "t.parquet"
    pq.write_table(pa.Table.from_pylist([], schema=SCHEMAS[table]), f)
    read = {r[0]: r[1] for r in duckdb.sql(f"describe select * from read_parquet('{f}')").fetchall()}
    _, _, obj = dbt_codegen.contract_of(table)
    assert {p["name"]: _norm(dbt_codegen.duckdb_type(p)) for p in obj["properties"]} == {
        k: _norm(v) for k, v in read.items()
    }


def test_the_base_tests_are_the_contracts_rules():
    """required -> not_null, enum -> accepted_values with the contract's values; every base model enforces its dbt
    contract and describes each column in the contract's words."""
    models = {
        m["name"]: m
        for m in yaml.safe_load((ROOT / "dbt/models/base/_base__models.yml").read_text())["models"]
    }
    assert sorted(models) == sorted(f"base_{t}" for t in dbt_codegen.TABLES)
    for t in dbt_codegen.TABLES:
        model, (_, _, obj) = models[f"base_{t}"], dbt_codegen.contract_of(t)
        assert model["config"]["contract"] == {"enforced": True}
        cols = {c["name"]: c for c in model["columns"]}
        assert list(cols) == [p["name"] for p in obj["properties"]]
        for p in obj["properties"]:
            tests = cols[p["name"]].get("data_tests") or []
            assert cols[p["name"]]["description"] == p["description"]
            assert ("not_null" in tests) == bool(p.get("required")), (t, p["name"])
            accepted = [x["accepted_values"]["arguments"]["values"] for x in tests if isinstance(x, dict)]
            assert accepted == ([[e["value"] for e in p["enum"]]] if p.get("enum") else []), (t, p["name"])
    status = next(c for c in models["base_fetches"]["columns"] if c["name"] == "status")
    assert status["data_tests"] == [{"accepted_values": {"arguments": {"values": ["ok", "error", "unavailable",
                                                                                  "crashed"]}}}]  # fmt: skip


def test_a_struct_field_named_like_a_keyword_is_quoted():
    """fetches.blocks has a field named `at`; unquoted, dbt's contract check is a DuckDB syntax error."""
    prop = {"name": "x", "logicalType": "object", "properties": [
        {"name": "at", "logicalType": "string", "physicalType": "string"}]}  # fmt: skip
    assert dbt_codegen.duckdb_type(prop) == 'struct("at" varchar)'
