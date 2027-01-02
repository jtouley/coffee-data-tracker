"""CI's parts of the test job (.github/workflows/ci.yml, the Makefile's PART): each test runs in exactly one. The smoke
job runs this file as well, so that it doesn't go with the part it is in."""

import json
import os
import re
import shutil
import subprocess
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
import yaml
from _pytest.mark.expression import Expression

from . import ci_scope
from .conftest import DBT_SECOND, DBT_THIRD, _filter_models, _start_drafts_early, _unaffected
from .lakehelp import assert_guards_passed, needs_dbt, run
from .lakehelp import product as catalog_product

ROOT = Path(__file__).resolve().parents[1]
MARKERS = ("dbt", "dbt_second", "dbt_third", "smoke")


def _parts() -> dict[str, Expression]:
    """The Makefile's `-m` expression of each part in CI's matrix."""
    said = dict(re.findall(r"^PART_(\S+) = (.+)$", (ROOT / "Makefile").read_text(), re.M))
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    matrix = jobs["test-part"]["strategy"]["matrix"]
    assert set(matrix) == {"part"}, "an exclude or include would change which parts run"
    fallback = re.fullmatch(
        r"\$\{\{ fromJSON\(needs.changes.outputs.parts \|\| '([^']+)'\) \}\}", matrix["part"]
    )
    assert fallback
    return {p: Expression.compile(said[p]) for p in json.loads(fallback[1])}


@pytest.mark.parametrize("has", list(product((False, True), repeat=len(MARKERS))))
def test_every_test_runs_in_exactly_one_part_and_the_smoke_tests_in_none(has):
    marked = dict(zip(MARKERS, has, strict=True))
    runs = [part for part, expression in _parts().items() if expression.evaluate(lambda name: marked[name])]
    assert len(runs) == (0 if marked["smoke"] else 1), runs


def test_the_files_of_the_second_and_third_dbt_part_exist():
    assert {name for name in DBT_SECOND | DBT_THIRD if not (ROOT / "tests" / name).is_file()} == set()


def test_drafts_start_in_separate_pairs_and_admin_shares_its_fixture():
    items = [
        SimpleNamespace(path=Path(f"test_{name}.py"), index=index)
        for index, name in enumerate(
            ("admin_browser", "admin_browser", "chain", "crawl_slo", "flags", "drafts", "drafts")
        )
    ]
    assert [item.index for item in _start_drafts_early(items)] == [0, 1, 5, 2, 6, 3, 4]


@pytest.mark.parametrize("second", [None, ("a", "pass"), ("b", "warn"), ("b", "skipped")])
def test_a_batch_requires_each_guard_to_pass_once(tmp_path, second):
    rows = [{"unique_id": "test.project.a", "status": "pass"}]
    if second:
        rows.append({"unique_id": f"test.project.{second[0]}", "status": second[1]})
    (tmp_path / "run_results.json").write_text(json.dumps({"results": rows}))
    with pytest.raises(AssertionError):
        assert_guards_passed(tmp_path, {"a", "b"})


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ([], "full"),
        (["app/views.py"], "app"),
        (["admin/main.py", "app/views.py"], "admin"),
        (["app/__init__.py"], "full"),
        (["app/main.py", "src/coffeedata/lake.py"], "full"),
        (["dbt/models/marts/dim_coffee.sql"], "sql"),
        (["dbt/tests/catalog_volume_vs_last_build.sql"], "sql"),
        (["dbt/models/marts/dim_coffee.sql", "dbt/macros/lake.sql"], "full"),
        (["dbt/models/marts/dim_coffee.sql", "tests/test_dbt.py"], "full"),
        (["dbt/models/marts/dim_coffee.yml"], "full"),
        (["dbt_usage/models/marts/other.sql"], "full"),
        (["contracts/internal/a.yaml"], "full"),
        (["uv.lock"], "full"),
        ([".github/workflows/ci.yml"], "full"),
    ],
)
def test_only_isolated_application_or_model_changes_narrow_ci(files, expected):
    assert ci_scope.scope(files) == expected


@pytest.mark.parametrize("status", ["A", "D", "T"])
def test_a_change_besides_edits_keeps_full_ci(monkeypatch, status):
    data = f"M\0app/main.py\0{status}\0app/views.py\0".encode()
    monkeypatch.setattr(ci_scope.subprocess, "check_output", lambda *args: data)
    assert ci_scope.modified("base") == []


def test_app_parts_include_browser_coverage():
    assert ci_scope.APP_PARTS == {"app": ["rest"], "admin": ["dbt-3", "rest"]}
    assert set(_parts()) == {"dbt-1", "dbt-2", "dbt-3", "rest"}


def test_only_known_unaffected_models_can_be_omitted():
    nodes = {
        f"model.coffee.{name}": {
            "name": name,
            "resource_type": "model",
            "original_file_path": f"models/{name}.sql",
        }
        for name in ("changed", "downstream", "unrelated")
    }
    affected = {"model.coffee.changed", "model.coffee.downstream"}
    files = ["dbt/models/changed.sql"]
    manifest = {"nodes": nodes}
    names = ci_scope.unaffected(files, manifest, affected)
    assert names == ["unrelated"]
    nodes["test.coffee.gate"] = {
        "name": "gate",
        "resource_type": "test",
        "original_file_path": "tests/gate.sql",
    }
    assert ci_scope.unaffected(["dbt/tests/gate.sql"], manifest, {"test.coffee.gate"}) == [
        "changed",
        "downstream",
        "unrelated",
    ]
    assert ci_scope.unaffected(files, manifest, set()) == []
    assert ci_scope.unaffected([*files, "dbt/models/missing.sql"], manifest, affected) == []

    def omit(*selectors):
        return _unaffected(SimpleNamespace(callspec=SimpleNamespace(params={"dbt_select": selectors})), names)

    assert omit("+unrelated")
    assert not omit("+unrelated", "+downstream")
    assert not omit("+unknown")
    assert not omit("+changed")
    assert not omit("unrelated+")
    assert not _unaffected(SimpleNamespace(), names)


@pytest.mark.parametrize(
    ("files", "written"),
    [
        (["app/views.py"], 'scope=app\nparts=["rest"]\n'),
        (["admin/main.py"], 'scope=admin\nparts=["dbt-3", "rest"]\n'),
        (["dbt/models/marts/dim_coffee.sql"], "scope=sql\n"),
        ([], "scope=full\n"),
    ],
)
def test_the_planner_names_parts_only_for_application_changes(monkeypatch, tmp_path, files, written):
    """No `parts` output is the workflow's full matrix (_parts reads its fallback)."""
    output = tmp_path / "output"
    monkeypatch.setenv("BASE_SHA", "base")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(ci_scope.sys, "argv", ["ci_scope.py", "scope"])
    monkeypatch.setattr(ci_scope, "modified", lambda base: files)
    ci_scope.main()
    assert output.read_text() == written


def test_only_wholly_unaffected_tests_are_deselected_and_each_is_reported():
    def item(*selectors):
        return SimpleNamespace(
            callspec=SimpleNamespace(params={"dbt_select": selectors} if selectors else {})
        )

    def narrowed(items):
        dropped: list = []
        config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: dropped.extend(items)))
        kept = list(items)
        _filter_models(kept, config, {"unrelated"})
        return kept, dropped

    unaffected, affected, unscoped = item("+unrelated"), item("+unrelated", "+changed"), item()
    assert narrowed([unaffected, affected, unscoped]) == ([affected, unscoped], [unaffected])
    assert narrowed([unaffected]) == ([unaffected], [])  # never an empty run


@needs_dbt
def test_a_changed_models_downstream_is_never_left_out(tmp_path, monkeypatch):
    """The planner over dbt's own graph, for a real edit in a copy of the project: the models it omits are exactly
    those that don't depend on the edited one, so no downstream model's tests, its uniqueness check included, go."""
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "dbt", repo / "dbt", ignore=shutil.ignore_patterns("target", "logs"))

    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)  # a git hook's GIT_DIR would commit to the repository it runs in

    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@t.test", "-c", "core.hooksPath=/dev/null"]
        return subprocess.check_output(["git", *who, *args], cwd=repo, text=True).strip()

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    edited = "dbt/models/intermediate/int_runs.sql"
    with (repo / edited).open("a") as f:
        f.write("\n-- edited\n")
    git("commit", "-qam", "edit")
    monkeypatch.chdir(repo)
    omitted = set(ci_scope.compare(base, ci_scope.modified(base)))

    from .test_dbt import _cached_manifest  # the same graph: the edit is a comment

    nodes = _cached_manifest().nodes
    models = {uid: node for uid, node in nodes.items() if node.resource_type == "model"}
    downstream = {uid for uid, node in models.items() if node.name == "int_runs"}
    while more := {u for u, n in models.items() if downstream & set(n.depends_on.nodes)} - downstream:
        downstream |= more
    assert omitted == {node.name for uid, node in models.items() if uid not in downstream}
    assert "fct_price_event" not in omitted and "stg_probes" in omitted


@needs_dbt
def test_the_in_process_runner_records_each_checks_result(lake, tmp_path):
    """test_dbt.run_dbt runs dbt inside the test worker. What it leaves in run_results.json is this run's: a pass, a
    failure, a check skipped behind a broken input, and nothing for a selector that matches nothing. Only a pass
    satisfies assert_guards_passed."""
    from .test_dbt import build, run_dbt

    check = "unique_key_fct_price_event_coffee_id__variant_id__run_date__event"

    def recorded() -> dict[str, str]:
        results = json.loads((tmp_path / "target" / "run_results.json").read_text())["results"]
        return {r["unique_id"].split(".")[2]: r["status"] for r in results}

    def did_not_pass(status: str | None) -> None:
        assert recorded().get(check) == status
        with pytest.raises(AssertionError):
            assert_guards_passed(tmp_path / "target", {check})

    run(lake, "2026-10-19", "onyxcoffeelab.com", [catalog_product("A")])
    build(lake, tmp_path, select="+fct_price_event", tests=False).close()
    assert run_dbt(lake, tmp_path, "test", "--select", check).returncode == 0
    assert_guards_passed(tmp_path / "target", {check})

    run_dbt(lake, tmp_path, "test", "--select", "no_such_check")
    did_not_pass(None)  # the pass above is not read again

    with duckdb.connect(str(tmp_path / "coffee.duckdb")) as con:
        con.execute("insert into fct_price_event select * from fct_price_event")
    assert run_dbt(lake, tmp_path, "test", "--select", check).returncode != 0
    did_not_pass("fail")

    next((lake.root / "snapshots").rglob("*.parquet")).write_bytes(b"not parquet")
    r = build(lake, tmp_path, check=False, select=("+fct_price_event", check))
    assert r.returncode != 0 and recorded()["base_snapshots"] == "error"
    did_not_pass("skipped")


def test_the_planner_compares_with_the_merge_commits_own_base(tmp_path, monkeypatch):
    """CI's checkout: a merge commit and its two parents, shallow. Main has moved since the pull request's event, so
    the event's base isn't in it; the merge's first parent always is, and leaves main's own changes out (#433)."""
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)  # a git hook's GIT_DIR would commit to the repository it runs in
    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    origin.mkdir()

    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@t.test", "-c", "core.hooksPath=/dev/null"]
        subprocess.run(["git", *who, *args], cwd=origin, check=True)

    def commit(name, text):
        (origin / name).write_text(text)
        git("add", ".")
        git("commit", "-qm", text)

    git("init", "-qb", "main")
    commit("pulled.sql", "old")
    commit("merged.sql", "old")
    git("checkout", "-qb", "pull")
    commit("pulled.sql", "new")
    git("checkout", "-q", "main")
    commit("merged.sql", "new")
    git("merge", "-q", "--no-ff", "-m", "merge", "pull")
    subprocess.run(["git", "clone", "-q", "--depth=2", origin.as_uri(), str(checkout)], check=True)
    monkeypatch.chdir(checkout)
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["changes"]["steps"]
    bases = [step["env"]["BASE_SHA"] for step in steps if "ci_scope.py" in step.get("run", "")]
    assert len(bases) == 2
    for base in bases:
        assert ci_scope.modified(base) == ["pulled.sql"]
