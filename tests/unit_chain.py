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


def staged(folder: Path, project: Path) -> dict[str, str]:
    """What covenant tells dbt of a build's raw files: their folder, and how many of them each table has."""
    read = {
        t
        for f in project.glob("models/**/*.sql")
        for t in re.findall(r"covenant_files\('(\w+)'", f.read_text())
    }
    counts = {table: len([*(folder / table).glob("**/*.parquet")]) for table in sorted(read)}
    return {"COVENANT_STAGED": str(folder), "COVENANT_STAGED_FILES": json.dumps(counts)}


def compiled(project: Path, work: Path, variables: dict, database: str = "usage") -> dict:
    """The project's manifest with every model's SQL compiled under `variables`. The relations in it are named
    <database>.main.<model>, after the file it is compiled for: an empty build/<database>.duckdb of `work`,
    the path the project accepts (only_into in its covenant.yaml). `database` is the project's own: usage or importers."""
    (work / "build").mkdir(parents=True, exist_ok=True)
    run = [sys.executable, "-m", "dbt.cli.main", "compile", "--project-dir", str(project), "--profiles-dir",
           str(project), "--target-path", str(work), "--log-path", str(work), "--no-partial-parse",
           "--no-send-anonymous-usage-stats", "--vars", json.dumps(variables)]  # fmt: skip
    env = {"PATH": "/usr/bin:/bin", "COVENANT_WAREHOUSE": f"build/{database}.duckdb"}
    env |= staged(work / "staged", project)  # no files: the SQL is compiled, and run on given rows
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


def _order(case: dict, models: dict, given: dict) -> list[str]:
    """The case's model behind every one that has to be made for it, down to the given rows."""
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
    return order


def run_case(case: dict, manifest: dict, built: Path, database: str = "usage") -> None:
    """Fail unless the case's model, built from its given rows, holds its expected rows: the columns `expect` names,
    as a multiset. `built` is a database of the project's own build, for the columns and types of each table, and
    where a `format: sql` fixture's `<schema>.<model>` is read from."""
    models = _models(manifest)
    given = {re.fullmatch(r"ref\('(\w+)'\)", g["input"])[1]: g for g in case["given"]}
    assert len(given) == len(case["given"]), f"{case['name']}: a model is given twice"
    assert case["model"] in models, f"{case['name']}: no model {case['model']}"
    assert given.keys() <= models.keys(), f"{case['name']}: no model {sorted(given.keys() - models.keys())}"
    order = _order(case, models, given)
    nodes = [n for n in manifest["nodes"].values() if n["resource_type"] == "model"]
    inlined = {n["name"] for n in nodes if n["config"]["materialized"] == "ephemeral"}
    # a covenant seed stands in a schema of its own, as the compiled SQL names it
    at = {n["name"]: f'{n["schema"]}."{n["name"]}"' for n in nodes}
    inlined_sql = {c["id"].split(".")[-1]: c["sql"] for n in nodes for c in n["extra_ctes"]}
    with duckdb.connect() as con:
        con.execute("set TimeZone = 'UTC'")
        con.execute(f"attach ':memory:' as {database}")
        con.execute(f"attach '{built}' as built (read_only)")
        for schema in {n["schema"] for n in nodes} - {"main"}:
            con.execute(f"create schema {database}.{schema}")
        for name, fixture in given.items():
            if name in inlined:  # it left no table to copy, so its rows are SQL with every column
                con.execute(f"create table {database}.main.{name} as {fixture['rows']}")
                continue
            con.execute(f"create table {database}.{at[name]} as select * from built.{at[name]} limit 0")
            con.execute("use built")
            _insert(con, f"{database}.{at[name]}", fixture)
            con.execute("use memory")
        for name in order:
            sql = models[name][0]
            # dbt wrote the SQL of a model that leaves no table into this one: the given rows stand there
            for written in inlined & given.keys():
                sql = sql.replace(
                    inlined_sql[written], f" __dbt__cte__{written} as (from {database}.main.{written})"
                )
            con.execute(f"create table {database}.main.{name} as {sql}")
        rows = case["expect"]["rows"]
        columns = ", ".join(f'"{c}"' for c in dict.fromkeys(c for row in rows for c in row))
        got = f"select {columns} from {database}.main.{case['model']}"
        con.execute(f"create table want as {got} limit 0")
        _insert(con, "want", {"rows": rows})
        missing = con.execute(f"select * from want except all {got}").fetchall()
        extra = con.execute(f"{got} except all select * from want").fetchall()
        assert not missing and not extra, (
            f"{case['name']}: expected and not there {missing}, there and not expected {extra}"
        )
