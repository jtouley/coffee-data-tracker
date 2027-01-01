"""CI's parts of the test job (.github/workflows/ci.yml, the Makefile's PART): each test runs in exactly one. The smoke
job runs this file as well, so that it doesn't go with the part it is in."""

import json
import re
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from _pytest.mark.expression import Expression

from tests import ci_scope
from tests.ci.layout import violations
from tests.conftest import DBT_SECOND, DBT_THIRD, _dbt_part, _start_drafts_early, _unaffected
from tests.lakehelp import assert_guards_passed

ROOT = Path(__file__).resolve().parents[2]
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


def test_nested_files_use_their_own_partition(monkeypatch):
    tests = ROOT / "tests"
    assert not DBT_SECOND & DBT_THIRD
    assert _dbt_part(tests / "test_quality.py") == "dbt_second"
    assert _dbt_part(tests / "ci/test_quality.py") is None
    monkeypatch.setattr("tests.conftest.DBT_THIRD", {"ci/test_quality.py"})
    assert _dbt_part(tests / "ci/test_quality.py") == "dbt_third"
    assert _dbt_part(Path(__file__)) is None


@pytest.mark.parametrize("name", ["test_new.py", "new_test.py"])
def test_only_existing_flat_tests_are_allowed(tmp_path, name):
    (tmp_path / "feature").mkdir()
    (tmp_path / "feature" / name).touch()
    (tmp_path / "conftest.py").touch()
    (tmp_path / "helpers.py").touch()
    assert not violations(tmp_path, set())
    assert violations(tmp_path, {name}) == [f"Remove {name} from tests/ci/flat_modules.txt"]
    (tmp_path / name).touch()
    assert violations(tmp_path, set()) == [f"Move tests/{name} into its feature directory"]
    assert not violations(tmp_path, {name})
