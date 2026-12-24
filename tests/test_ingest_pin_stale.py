"""The stale image pin alert (#336): scripts/ingest_pin.py, and ingest-pin.yml's issue step with a stand-in `gh`."""

import base64
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ingest_pin.py"
WORKFLOW = ROOT / ".github" / "workflows" / "ingest-pin.yml"
REPO = "owner/repo"
DIGEST = "sha256:" + "a" * 64
COMMIT = "1" * 40

_spec = importlib.util.spec_from_file_location("ingest_pin", SCRIPT)
pin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pin)


def attestation(digest=DIGEST, commit=COMMIT, repo=REPO, path=pin.WORKFLOW, ref=pin.REF) -> dict:
    url = f"https://github.com/{repo}"
    statement = {
        "subject": [{"name": "ingest", "digest": {"sha256": digest.removeprefix("sha256:")}}],
        "predicate": {
            "buildDefinition": {
                "externalParameters": {"workflow": {"ref": ref, "repository": url, "path": path}},
                "resolvedDependencies": [{"uri": f"git+{url}@{ref}", "digest": {"gitCommit": commit}}],
            }
        },
    }
    payload = base64.b64encode(json.dumps(statement).encode()).decode()
    return {"bundle": {"dsseEnvelope": {"payload": payload}}}


# --- the pin and its provenance -----------------------------------------------------------------------------------


def test_the_checked_in_pin_is_read():
    text = (ROOT / pin.CI_TFVARS).read_text()
    assert f'/ingest@{pin.pinned_digest(text)}"' in text


@pytest.mark.parametrize(
    "text",
    [
        "",
        'ingest_image = "r/ingest:latest"\n',
        f'ingest_image = "r/app@{DIGEST}"\n',
        f'ingest_image = "r/ingest@{DIGEST}"\n' * 2,
        f'ingest_image = "r/ingest@{DIGEST}"\n  ingest_image = "x"\n',
    ],
    ids=["none", "tag", "app-image", "twice", "indented-second"],
)
def test_a_pin_that_is_not_one_digest_is_refused(text):
    with pytest.raises(pin.Unreadable):
        pin.pinned_digest(text)


def test_the_commit_comes_from_the_provenance():
    assert pin.built_from({"attestations": [attestation(), attestation()]}, DIGEST, REPO) == COMMIT


@pytest.mark.parametrize(
    "doc",
    [
        {"attestations": []},
        {},
        {"attestations": [{"bundle": {}}]},
        {"attestations": [attestation(digest="sha256:" + "b" * 64)]},
        {"attestations": [attestation(repo="someone/else")]},
        {"attestations": [attestation(path=".github/workflows/ci.yml")]},
        {"attestations": [attestation(ref="refs/heads/topic")]},
        {"attestations": [attestation(commit="abc123")]},
        {"attestations": [attestation(), attestation(commit="2" * 40)]},
    ],
    ids=["none", "no-key", "malformed", "digest", "repo", "workflow", "branch", "short-sha", "two-commits"],
)
def test_provenance_that_does_not_match_is_refused(tmp_path, doc):
    path = tmp_path / "a.json"
    path.write_text(json.dumps(doc))
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "commit", str(path), DIGEST, REPO], capture_output=True, text=True
    )
    assert (done.returncode, done.stdout) == (2, "") and "ingest-pin:" in done.stderr


# --- what main has that the image doesn't -------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", *who, *args], cwd=tmp_path, env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(path, subject="a change"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(subject)
        git("add", "-A")
        git("commit", "-q", "-m", subject)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    return tmp_path, commit


@pytest.mark.parametrize(
    "path, stale",
    [
        ("dbt/models/a.sql", True),
        ("src/coffeedata/cli.py", True),
        ("contracts/public.yaml", True),
        ("uv.lock", True),
        ("ingest.Dockerfile", True),
        ("src/terraform/ci.tfvars", False),
        ("src/coffeedata/templates/index.html", False),
        ("app/main.py", False),
        ("docs/a.md", False),
    ],
)
def test_only_a_change_to_what_the_image_runs_makes_the_pin_stale(repo, path, stale):
    root, commit = repo
    built = commit("dbt/first.sql")
    assert pin.missing(built, cwd=root) == []
    changed = commit(path, "Clean the states")
    found = pin.missing(built, cwd=root)
    assert [(sha, title) for sha, _, title in found] == ([(changed, "Clean the states")] if stale else [])


def test_a_commit_that_is_not_on_main_is_refused(repo):
    root, commit = repo
    commit("dbt/first.sql")
    for sha in (COMMIT, "HEAD", "--all"):
        with pytest.raises(pin.Unreadable):
            pin.missing(sha, cwd=root)


def test_the_issue_lists_the_commits_as_inert_text():
    title = "Fix `x` for @someone [link](http://e.example) <img src=x>"
    body = pin.issue_body(COMMIT, [("2" * 40, "2026-12-20", title)] * (pin.MAX_LISTED + 3), REPO)
    assert body.startswith(pin.MARKER) and "2026-12-20" in body and "and 3 more" in body
    assert "@someone" not in body and "[link](" not in body and "<img" not in body.replace("\\<img", "")


# --- the workflow -------------------------------------------------------------------------------------------------


def _job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["check"]


def test_the_workflow_has_only_the_permissions_it_uses():
    wf = yaml.safe_load(WORKFLOW.read_text())
    assert wf["permissions"] == {}
    assert _job()["permissions"] == {"contents": "read", "attestations": "read", "issues": "write"}
    assert "secrets." not in WORKFLOW.read_text()


GH = """#!/bin/bash
echo "$*" >> "$CALLS"
case "$*" in
  *"issues?labels="*) echo "$OPEN" ;;
  *"--jq .number"*) echo 7 ;;
  *"/labels/"*) exit "$NO_LABEL" ;;
esac
"""


@pytest.mark.parametrize(
    "verdict, open_issue, no_label, rc, wrote",
    [
        ("current", "", 0, 0, []),
        ("current", "5", 0, 0, ["issues/5/comments", "issues/5 -f state=closed"]),
        ("stale", "", 0, 0, ["repos/owner/repo/issues -f title="]),
        ("stale", "", 1, 0, ["repos/owner/repo/labels -f name=", "repos/owner/repo/issues -f title="]),
        ("stale", "5", 0, 0, ["issues/5 -F body="]),
        ("", "5", 0, 1, []),
    ],
    ids=["current", "closes", "opens", "opens-first-label", "updates", "no-verdict"],
)
def test_the_issue_step_keeps_one_issue(tmp_path, verdict, open_issue, no_label, rc, wrote):
    (run,) = [s["run"] for s in _job()["steps"] if s.get("name") == "Open, update or close the issue"]
    gh = tmp_path / "gh"
    gh.write_text(GH)
    gh.chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "CALLS": str(calls),
        "OPEN": open_issue,
        "NO_LABEL": str(no_label),
        "VERDICT": verdict,
        "LABEL": "stale-ingest-pin",
        "GITHUB_REPOSITORY": REPO,
        "RUNNER_TEMP": str(tmp_path),
    }
    done = subprocess.run(["bash", "-eo", "pipefail", "-c", run], env=env, capture_output=True, text=True)
    assert done.returncode == rc, done.stdout + done.stderr
    writes = [c for c in calls.read_text().splitlines() if "-X POST" in c or "-X PATCH" in c]
    assert len(writes) == len(wrote) and all(w in c for w, c in zip(wrote, writes, strict=True))
