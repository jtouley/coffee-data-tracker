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

from .conftest import DBT_SECOND, DBT_THIRD, _start_drafts_early
from .lakehelp import assert_guards_passed

ROOT = Path(__file__).resolve().parents[1]
MARKERS = ("dbt", "dbt_second", "dbt_third", "smoke")


def _parts() -> dict[str, Expression]:
    """The Makefile's `-m` expression of each part in CI's matrix."""
    said = dict(re.findall(r"^PART_(\S+) = (.+)$", (ROOT / "Makefile").read_text(), re.M))
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    matrix = jobs["test-part"]["strategy"]["matrix"]
    assert set(matrix) == {"part"}, "an exclude or include would change which parts run"
    return {p: Expression.compile(said[p]) for p in matrix["part"]}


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
