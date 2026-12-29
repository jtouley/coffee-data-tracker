"""dbt unit cases whose rule goes over several models. dbt's unit tests give a model its direct refs only; here the
`given` rows stand in for models further down, and every model between them and `model` is built from them, from the
SQL dbt compiled. The cases are written as dbt's (name, model, overrides.vars, given, expect), and as in dbt, a model
the chain reads and the case doesn't give rows is an error: an empty table is `rows: []`."""

import json
import re
import subprocess
import sys
from pathlib import Path

import duckdb


def compiled(project: Path, work: Path, variables: dict) -> dict:
    """The project's manifest with every model's SQL compiled under `variables`. The relations in it are named
    usage.main.<model>, after the file it is compiled for: an empty build/usage.duckdb of `work`,
    the path the project accepts (macros/private_target.sql)."""
    (work / "build").mkdir(parents=True, exist_ok=True)
    run = [sys.executable, "-m", "dbt.cli.main", "compile", "--project-dir", str(project), "--profiles-dir",
           str(project), "--target-path", str(work), "--log-path", str(work), "--no-partial-parse",
           "--no-send-anonymous-usage-stats", "--vars", json.dumps(variables)]  # fmt: skip
    env = {"PATH": "/usr/bin:/bin", "COVENANT_WAREHOUSE": "build/usage.duckdb"}
    subprocess.run(run, cwd=work, env=env, check=True, capture_output=True)
    return json.loads((work / "manifest.json").read_text())


def _models(manifest: dict) -> dict[str, tuple[str, list[str]]]:
    nodes = [n for n in manifest["nodes"].values() if n["resource_type"] == "model"]
    return {
        n["name"]: (n["compiled_code"], [u.split(".")[-1] for u in n["depends_on"]["nodes"]]) for n in nodes
    }


def _insert(con, table: str, fixture: dict) -> None:
    if fixture.get("format") == "sql":
        con.execute(f"insert into {table} by name {fixture['rows']}")
        return
    for row in fixture["rows"]:
        names = ", ".join(f'"{column}"' for column in row)
        con.execute(f"insert into {table} ({names}) values ({', '.join('?' * len(row))})", list(row.values()))


def run_case(case: dict, manifest: dict, built: Path) -> None:
    """Fail unless the case's model, built from its given rows, holds its expected rows: the columns `expect` names,
    as a multiset. `built` is a database of the project's own build, for the columns and types of each table."""
    models = _models(manifest)
    given = {re.fullmatch(r"ref\('(\w+)'\)", g["input"])[1]: g for g in case["given"]}
    assert len(given) == len(case["given"]), f"{case['name']}: a model is given twice"
    assert case["model"] in models, f"{case['name']}: no model {case['model']}"
    assert given.keys() <= models.keys(), f"{case['name']}: no model {sorted(given.keys() - models.keys())}"
    order, read = [], set()

    def visit(name: str) -> None:
        if name in order:
            return
        refs = models[name][1]
        assert refs, f"{case['name']}: {name} is read and reads no model; give its rows"
        for ref in refs:
            if ref in given:
                read.add(ref)
            else:
                visit(ref)
        order.append(name)

    visit(case["model"])
    assert read == given.keys(), f"{case['name']}: given and never read: {sorted(given.keys() - read)}"
    with duckdb.connect() as con:
        con.execute("set TimeZone = 'UTC'")
        con.execute("attach ':memory:' as usage")
        con.execute(f"attach '{built}' as built (read_only)")
        for name, fixture in given.items():
            con.execute(f"create table usage.main.{name} as select * from built.main.{name} limit 0")
            _insert(con, f"usage.main.{name}", fixture)
        for name in order:
            con.execute(f"create table usage.main.{name} as {models[name][0]}")
        rows = case["expect"]["rows"]
        columns = ", ".join(f'"{c}"' for c in dict.fromkeys(c for row in rows for c in row))
        got = f"select {columns} from usage.main.{case['model']}"
        con.execute(f"create table want as {got} limit 0")
        _insert(con, "want", {"rows": rows})
        missing = con.execute(f"select * from want except all {got}").fetchall()
        extra = con.execute(f"{got} except all select * from want").fetchall()
        assert not missing and not extra, (
            f"{case['name']}: expected and not there {missing}, there and not expected {extra}"
        )
