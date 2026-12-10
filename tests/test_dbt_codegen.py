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


def _dbt_sources() -> list[Path]:
    """The dbt project's committed SQL, Python and YAML files (not dbt's own target/ or logs/ output)."""
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "dbt"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [ROOT / f for f in out.split() if f.endswith((".sql", ".py", ".yml")) and (ROOT / f).is_file()]


def test_the_committed_files_are_what_the_generator_writes():
    """The drift guard: a hand edit, or a contract change without `make contracts`, fails here."""
    assert dbt_codegen.stale() == [], "run make contracts"


def test_a_stale_or_stray_file_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(dbt_codegen, "BASE", tmp_path / "base")
    monkeypatch.setattr(dbt_codegen, "STAGING", tmp_path / "staging")  # never the repo's own files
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
    for p in _dbt_sources():
        if p.name != "lake.sql":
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


# --- Staging from configuration (dbt/staging.yml) ------------------------------------------------------------------


def test_nothing_but_a_base_model_reads_the_lake():
    """Every raw read goes through a contract-derived base model: no other model, test or macro calls lake()."""
    readers = sorted(
        str(p.relative_to(ROOT))
        for p in _dbt_sources()
        if _LAKE.search(p.read_text()) and p.parent != ROOT / "dbt/models/base"
    )  # fmt: skip
    assert readers == [], readers


def _render(sql: str, vars_: dict) -> str:
    import jinja2

    return jinja2.Template(sql).render(
        ref=lambda name: name, var=lambda name: vars_[name], config=lambda **kw: ""
    )


def _staging(spec: dict, rows: list[dict], vars_: dict | None = None, table: str = "bags") -> list[dict]:
    """Generate a staging model from this spec, run it in DuckDB over these raw rows, and return its rows."""
    sql, _ = dbt_codegen.staging_model("stg_x", {"table": table, "description": "x"} | spec)
    con = duckdb.connect()
    con.register("rows", pa.Table.from_pylist(rows, schema=SCHEMAS[table]))
    con.execute(f"create view base_{table} as select * from rows")
    rel = con.execute(_render(sql, vars_ or {}))
    names = [d[0] for d in rel.description]
    return sorted((dict(zip(names, r, strict=True)) for r in rel.fetchall()), key=lambda r: str(r))


_BAG_COLUMNS = ["bag_id", "user_id", "coffee_id", "coffee_freetext", "roast_date", "opened_on", "finished_on",
                "weight_g", "photo_id", "read_json", "match_score"]  # fmt: skip


def _bag(bag_id, logged_at, **kw):
    from datetime import UTC, datetime

    return {"bag_id": bag_id, "logged_at": datetime(2026, 11, logged_at, tzinfo=UTC)} | kw


def test_the_patterns_select_rename_filter_default_pick_the_latest_and_drop_the_retracted():
    """Each pattern once, in DuckDB: a rename keeps its place, a null key is left out, a default fills a null, the
    latest record per key wins by the configured order, and a retraction drops the key (null reads as kept)."""
    spec = {
        "columns": [*_BAG_COLUMNS[:1], {"name": "user_id", "default": {"var": "owner_user_id"}}, *_BAG_COLUMNS[2:],
                    {"name": "updated_at", "from": "logged_at"}],
        "drop": ["deleted"], "not_null": ["bag_id"], "retracted": "deleted",
        "latest": {"key": ["bag_id"], "order": ["logged_at desc", "weight_g desc nulls last"]},
    }  # fmt: skip
    rows = [
        _bag("a", 1, weight_g=100),
        _bag("a", 2, weight_g=250, user_id="u1"),  # the later record wins
        _bag("b", 1, weight_g=340),
        _bag("b", 3, deleted=True),  # the latest record retracts b
        _bag("c", 2, weight_g=1, deleted=False),
        _bag("c", 2, weight_g=2, deleted=None),  # a tie: the next column
        _bag(None, 5, weight_g=9),  # no key: left out
    ]
    out = _staging(spec, rows, {"owner_user_id": "owner"})
    assert [(r["bag_id"], r["user_id"], r["weight_g"]) for r in out] == [("a", "u1", 250), ("c", "owner", 2)]
    assert list(out[0]) == [*_BAG_COLUMNS, "updated_at"]
    assert out[0]["updated_at"].day == 2


def test_match_vars_keeps_only_the_builds_model_and_version():
    from datetime import UTC, datetime

    at = datetime(2026, 11, 2, tzinfo=UTC)
    rows = [{"decided_at": at, "input_hash": h, "model": m, "definition": d, "label": "coffee"}
            for h, m, d in (("P", "m", "d"), ("Q", "other", "d"), ("R", "m", "old"))]  # fmt: skip
    spec = {"columns": ["input_hash", "label"], "drop": ["decided_at", "model", "definition"],
            "match_vars": {"model": "verdict_model", "definition": "verdict_definition"}}  # fmt: skip
    assert _staging(spec, rows, {"verdict_model": "m", "verdict_definition": "d"}, "verdicts") == [
        {"input_hash": "P", "label": "coffee"}
    ]


def test_the_patterns_tests_come_with_them():
    """A single-column key gets unique and not_null, a compound one the grain test; a not_null filter or a default
    gets not_null; a defaulted column with a contract enum gets accepted_values (the default could add a value; a
    passed-through enum is the base model's test, not repeated); configured tests are added, never replaced."""
    _, single = dbt_codegen.staging_model("stg_x", {
        "table": "run_overrides", "description": "x", "columns": ["roaster_id", "run_date", "action", "batch_id",
        "reason", {"name": "added_at", "default": "x", "data_tests": ["unique"]}], "not_null": ["roaster_id"],
        "latest": {"key": ["roaster_id", "run_date"], "order": ["added_at desc"]}})  # fmt: skip
    tests = {c["name"]: c.get("data_tests", []) for c in single["columns"]}
    assert single["data_tests"] == [{"grain": {"arguments": {"columns": ["roaster_id", "run_date"]}}}]
    assert tests["roaster_id"] == ["not_null"] and tests["added_at"] == ["not_null", "unique"]
    assert tests["action"] == []  # passed through: base_run_overrides tests it
    _, defaulted = dbt_codegen.staging_model("stg_x", {
        "table": "run_overrides", "description": "x", "columns": ["roaster_id", "run_date", "batch_id", "reason",
        "added_at", {"name": "action", "default": "accept"}]})  # fmt: skip
    assert defaulted["columns"][-1]["data_tests"] == [
        "not_null",
        {"accepted_values": {"arguments": {"values": ["accept", "reject", "use_batch"]}}},
    ]
    _, one = dbt_codegen.staging_model("stg_x", {
        "table": "verdicts", "description": "x", "columns": ["input_hash", "label"],
        "drop": ["decided_at", "model", "definition"], "latest": {"key": ["input_hash"], "order": ["label"]}})  # fmt: skip
    assert one["columns"][0]["data_tests"] == ["unique", "not_null"] and "data_tests" not in one


@pytest.mark.parametrize(
    "spec, error",
    [
        ({"columns": _BAG_COLUMNS}, r"neither output nor dropped: \['logged_at', 'deleted'\]"),
        ({"columns": [*_BAG_COLUMNS, "logged_at", "nope"], "drop": ["deleted"]}, "has no column nope"),
        ({"columns": _BAG_COLUMNS, "drop": ["logged_at", "deleted", "gone"]}, "drop names columns"),
        (
            {"columns": _BAG_COLUMNS, "drop": ["logged_at", "deleted"], "where": "x > 1"},
            r"unknown keys \['where'\]",
        ),
        (
            {
                "columns": _BAG_COLUMNS,
                "drop": ["logged_at", "deleted"],
                "latest": {"key": ["bag_id"], "order": ["md5(to_json(b))"]},
            },
            "is not '<column>",
        ),  # fmt: skip
        (
            {"columns": _BAG_COLUMNS, "drop": ["logged_at", "deleted"], "retracted": "deleted"},
            "retracted needs latest",
        ),
        (
            {
                "columns": [*_BAG_COLUMNS[:-1], {"name": "match_score", "default": [1]}],
                "drop": ["logged_at", "deleted"],
            },
            "default",
        ),  # fmt: skip
        (
            {
                "columns": _BAG_COLUMNS,
                "drop": ["logged_at", "deleted"],
                "latest": {"key": ["bag_id"], "order": ["logged_at desc"], "retracted": "deleted"},
            },
            r"latest takes exactly",
        ),  # fmt: skip
        (
            {
                "columns": _BAG_COLUMNS,
                "drop": ["logged_at", "deleted"],
                "latest": {"key": ["bag_id"], "order": []},
            },
            "latest needs a key and an order",
        ),  # fmt: skip
        (
            {"columns": _BAG_COLUMNS, "drop": ["logged_at", "deleted"], "materialized": "table"},
            "materialized_why",
        ),  # fmt: skip
    ],
    ids=[
        "unaccounted",
        "unknown_column",
        "stray_drop",
        "sql_in_yaml",
        "expression_order",
        "retract_alone",
        "bad_default",
        "nested_retracted",
        "no_order",
        "unexplained_table",
    ],
)
def test_the_config_refuses_what_the_patterns_cant_express(spec, error):
    """No SQL in the YAML: an expression, an unknown key or a column the contract lacks fails generation, so a model
    that needs more than the patterns stays hand-written."""
    with pytest.raises(dbt_codegen.ConfigError, match=error):
        dbt_codegen.staging_model("stg_x", {"table": "bags", "description": "x"} | spec)


def test_every_configured_model_reads_its_base_model_and_keeps_its_name():
    config = dbt_codegen.staging_config()
    for model, spec in config.items():
        sql = (ROOT / "dbt/models/staging/generated" / f"{model}.sql").read_text()
        assert f"from {{{{ ref('base_{spec['table']}') }}}}" in sql
        assert not (ROOT / "dbt/models/staging" / f"{model}.sql").exists(), (
            f"{model} is both generated and hand-written"
        )
