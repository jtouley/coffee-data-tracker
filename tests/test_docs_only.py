"""CI runs no tests on a pull request that changes only docs nothing reads (scripts/docs_only.py, ci.yml)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import docs_only

from . import docguard

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts/docs_only.py"
UNREAD = "docs/TRIAGE.md"
START = {
    UNREAD: "a\n",
    "CLAUDE.md": "a\n",
    "docs/ingestion/RUNBOOK.md": "a\n",
    "src/coffeedata/a.py": "a = 1\n",
    "src/coffeedata/coffee_definition.md": "a\n",
    "eval/sealed/GUIDE.md": "a\n",
    "scripts/docs_only.py": SCRIPT.read_text(),
}


CI = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
STEP = CI["test"]["steps"][1]["run"]


def _git(repo: Path, *args: str) -> None:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *who, *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path) -> Path:
    _git(tmp_path, "init", "-q")
    for name, text in START.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "start")
    return tmp_path


def _answer(repo: Path) -> str:
    """What ci.yml's step, run as written, gives for a pull request with the changes now in the checkout."""
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change", "--allow-empty")
    out = repo.parent / f"{repo.name}-output"
    out.unlink(missing_ok=True)
    env = os.environ | {"GITHUB_OUTPUT": str(out)}
    subprocess.run(["bash", "-e", "-c", STEP], cwd=repo, env=env, check=True, capture_output=True)
    return out.read_text()


def _edit(repo: Path, *names: str) -> None:
    for name in names:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        with (repo / name).open("a") as f:
            f.write("b\n")


@pytest.mark.parametrize(
    "names",
    [["CLAUDE.md"], [UNREAD, "CLAUDE.md"], ["docs/design/new.md"], ["runbook/new page é.md"], ["AGENTS.md"]],
)
def test_edited_or_new_docs_that_nothing_reads_are_docs_only(repo, names):
    _edit(repo, *names)
    assert _answer(repo) == "docs_only=true\n"


@pytest.mark.parametrize(
    "names",
    [
        ["docs/ingestion/RUNBOOK.md"],  # tests read it
        [UNREAD, "docs/ingestion/RUNBOOK.md"],
        [UNREAD, "src/coffeedata/a.py"],
        ["src/coffeedata/coffee_definition.md"],  # a prompt
        ["eval/sealed/GUIDE.md"],  # a labeling definition
        ["marketplace/LISTING.md"],  # the build reads it
        [".github/pull_request_template.md"],
        ["docs/check.py"],
        ["docs/x.md\n.py"],
        [],
    ],
)
def test_anything_else_runs_every_test(repo, names):
    _edit(repo, *names)
    assert _answer(repo) == "docs_only=false\n"


def test_a_deleted_or_renamed_doc_runs_every_test(repo):
    (repo / UNREAD).rename(repo / "docs/OTHER.md")
    assert _answer(repo) == "docs_only=false\n"
    (repo / "docs/OTHER.md").unlink()
    assert _answer(repo) == "docs_only=false\n"


def test_a_symlink_or_an_executable_doc_runs_every_test(repo):
    (repo / "docs/LINK.md").symlink_to("../src/coffeedata/a.py")
    assert _answer(repo) == "docs_only=false\n"
    (repo / UNREAD).chmod(0o755)
    assert _answer(repo) == "docs_only=false\n"


def test_a_pull_request_that_loosens_the_rule_is_judged_by_the_old_one(repo):
    script = repo / "scripts/docs_only.py"
    loose = script.read_text().replace(docs_only.DOC.pattern, ".*")
    assert loose != script.read_text()
    script.write_text(loose)
    assert _answer(repo) == "docs_only=false\n"
    _edit(repo, "src/coffeedata/a.py")
    assert (
        _answer(repo) == "docs_only=true\n"
    )  # once merged, the loose rule decides: the change above did matter


def test_a_base_without_the_script_runs_every_test(repo):
    _git(repo, "rm", "-q", "scripts/docs_only.py")
    _git(repo, "commit", "-qm", "older base")
    _edit(repo, UNREAD)
    assert _answer(repo) == ""


def test_an_unreadable_diff_fails_instead_of_skipping(repo):
    cmd = [sys.executable, "-I", str(SCRIPT), "HEAD^9", "HEAD"]
    done = subprocess.run(cmd, cwd=repo, capture_output=True, text=True)
    assert done.returncode != 0 and done.stdout == ""


def test_the_docs_on_the_read_list_exist():
    assert [d for d in docs_only.READ if not (ROOT / d).is_file()] == []


def test_a_test_that_opens_an_unlisted_doc_fails():
    with pytest.raises(AssertionError, match=r"docs/TRIAGE\.md is opened by a test"):
        (ROOT / UNREAD).read_text()
    assert (ROOT / "docs/ingestion/RUNBOOK.md").read_text()
    docguard.allow(True)  # as an `every_file` test; the fixture in conftest.py takes it back
    assert (ROOT / UNREAD).read_text()


SKIP = "steps.changed.outputs.docs_only != 'true'"
SETUP = {  # what the test job still does: the three tests that open every file need Python
    "test": ["actions/checkout", "changed", "astral-sh/setup-uv", "uv sync --locked", "make test-docs"],
    "smoke-part": ["actions/checkout", "changed"],
}


@pytest.mark.parametrize("job", SETUP)
def test_ci_skips_only_the_slow_steps_and_only_on_a_pull_request_into_main(job):
    steps = CI[job]["steps"]
    kept = [s for s in steps if SKIP not in str(s.get("if"))]
    names = [s.get("id") or (s.get("uses") or s["run"]).split("@")[0] for s in kept]
    assert [n for n in names if n != "actions/upload-artifact"] == SETUP[job]
    changed = steps[1]
    assert changed["if"] == "github.event_name == 'pull_request' && github.base_ref == 'main'"
    assert changed["run"] == STEP and "continue-on-error" not in changed
    assert steps[0]["with"]["fetch-depth"] == 2
    if job == "test":
        assert kept[4]["if"] == "steps.changed.outputs.docs_only == 'true'"
