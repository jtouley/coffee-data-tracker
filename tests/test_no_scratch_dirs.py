"""The `no-scratch-dirs` pre-commit hook (CLAUDE.md, "Keep the repo clean", rule 1): its pattern catches files under
a `notes/`, `tmp/` or `.context/` directory at any depth, and nothing else; and no tracked file matches it, including
the paths pre-commit's global `exclude` hides from every hook."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _hook() -> dict:
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    hooks = [h for repo in config["repos"] for h in repo["hooks"] if h["id"] == "no-scratch-dirs"]
    assert len(hooks) == 1
    return hooks[0]


def test_the_hook_fails_whatever_it_matches():
    assert _hook()["language"] == "fail"


@pytest.mark.parametrize(
    "path",
    ["notes/plan.md", "tmp/run.log", ".context/review.md", "docs/notes/x.md", "src/coffeedata/tmp/a.py"],
)
def test_scratch_paths_are_caught(path):
    assert re.search(_hook()["files"], path)


@pytest.mark.parametrize(
    "path",
    ["docs/notes.md", "release-notes/x.md", "src/tmpl/a.html", "tmp.txt", "context/x.md", "a/my-notes/b"],
)
def test_other_paths_pass(path):
    assert not re.search(_hook()["files"], path)


@pytest.mark.every_file
def test_no_tracked_file_is_scratch():
    files = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    pattern = re.compile(_hook()["files"])
    assert [f for f in files.split("\0") if pattern.search(f)] == []
