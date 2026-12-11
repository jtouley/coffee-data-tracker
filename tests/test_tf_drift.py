"""The weekly drift check: scripts/tf_drift.py, terraform-apply.yml's `drift` and `drift-issue` jobs, and
terraform-drift.yml, which starts them on a schedule.

The check alerts and never applies. The workflow tests run the jobs' scripts as written, with stand-ins for
`terraform` and `gh` on a private PATH (the real ones are never run); the Terraform stand-in prints fake secret values,
which must never reach the log, the outputs or the issue.
"""

import copy
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "tf_drift.py"
FIXTURES = ROOT / "tests" / "fixtures" / "tf_plan"
WORKFLOWS = ROOT / ".github" / "workflows"
APPLY = WORKFLOWS / "terraform-apply.yml"
SCHEDULE = WORKFLOWS / "terraform-drift.yml"
RUN_URL = "https://github.com/owner/repo/actions/runs/123"
SHA = "f" * 40

_spec = importlib.util.spec_from_file_location("tf_drift", SCRIPT)
drift = importlib.util.module_from_spec(_spec)
sys.modules["tf_drift"] = drift
_spec.loader.exec_module(drift)
guard = drift.guard


def doc(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def run(*args):
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True)


def write(tmp_path: Path, d: dict) -> str:
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(d))
    return str(p)


# --- tf_drift.py ------------------------------------------------------------------------------------------------


def test_exit_code_0_is_no_drift_without_reading_a_plan():
    r = run("verdict", "0", "/nonexistent.json")
    assert (r.returncode, r.stdout) == (0, "none\n")
    assert run("verdict", "0").stdout == "none\n"


@pytest.mark.parametrize("rc", ["1", "3", "127"])
def test_exit_code_1_or_any_other_is_a_failed_plan(rc):
    r = run("verdict", rc, str(FIXTURES / "good.json"))
    assert (r.returncode, r.stdout) == (1, "")


def test_exit_code_2_with_changes_is_drift():
    r = run("verdict", "2", str(FIXTURES / "good.json"))
    assert (r.returncode, r.stdout) == (0, "drift\n")


@pytest.mark.parametrize(
    "args", [("verdict", "2"), ("verdict", "2", "/nonexistent.json"), ("verdict", "x"), ()]
)
def test_exit_code_2_needs_a_readable_plan_and_bad_usage_fails_closed(args, tmp_path):
    assert run(*args).returncode == 2
    bad = tmp_path / "bad.json"
    bad.write_text('{"format_version": "1.2", "resource_changes": "x"}')
    r = run("verdict", "2", str(bad))
    assert (r.returncode, r.stdout) == (2, "")


def test_the_drift_decision_is_tf_plan_guards_material(monkeypatch):
    """tf_plan_guard.material (#295) is the one place the decision is made: whatever it says, the drift check
    follows, so it can never disagree with the apply workflow's "nothing to approve"."""
    plan = guard.load(json.dumps(doc("good")))
    monkeypatch.setattr(guard, "material", lambda p: False)
    assert drift.verdict(2, json.dumps(doc("good"))) == "revision-only"
    monkeypatch.setattr(guard, "material", lambda p: True)
    assert drift.is_drift(plan) is True
    assert "TODO" not in SCRIPT.read_text()


def _revision_only() -> dict:
    def service(revision):
        image = "us-central1-docker.pkg.dev/coffee-data-tracker/registry-coffee/app@sha256:" + "a" * 64
        return {
            "name": "registry-coffee",
            "template": [{"revision": revision, "containers": [{"image": image}]}],
        }

    d = copy.deepcopy(doc("good"))
    d["resource_changes"] = [
        {
            "address": "google_cloud_run_v2_service.app",
            "mode": "managed",
            "type": "google_cloud_run_v2_service",
            "name": "app",
            "change": {
                "actions": ["update"],
                "before": service("registry-coffee-00042-abc"),
                "after": service(None),
                "after_unknown": {},
                "before_sensitive": {},
                "after_sensitive": {},
            },
        }
    ]
    d.pop("output_changes", None)
    return d


def test_a_deploys_revision_name_alone_is_not_drift():
    assert guard.revision_only_services(guard.load(json.dumps(_revision_only()))) == ["app"]
    assert drift.verdict(2, json.dumps(_revision_only())) == "revision-only"
    d = _revision_only()
    d["resource_changes"].append(
        copy.deepcopy(doc("good"))["resource_changes"][9]
    )  # and an alert policy: drift
    assert drift.verdict(2, json.dumps(d)) == "drift"


def test_the_issue_body_is_fixed_text_and_the_guards_rendered_list_only(tmp_path):
    d = doc("good")
    r = run("issue", write(tmp_path, d), RUN_URL, SHA)
    assert r.returncode == 0
    lines = r.stdout.splitlines()
    render = guard.render(guard.load(json.dumps(d))).splitlines()
    assert lines == [*drift.HEADER, f"Run: {RUN_URL} (commit `{SHA[:12]}`)", "", *render]
    assert "`create` `google_monitoring_alert_policy.job_failed`" in r.stdout
    # every value in the plan's variables, before and after, stays out
    for value in ("000000-AAAAAA-111111", "owner@example.com", "203.0.113.10", "sha256", "10.8.0.0/26"):
        assert value not in r.stdout


def test_an_unscrubbable_change_list_gives_fixed_text_only(tmp_path):
    d = doc("good")
    extra = copy.deepcopy(next(rc for rc in d["resource_changes"] if rc["address"].endswith("job_failed")))
    extra["address"] = 'google_monitoring_alert_policy.by_key["owner@example.com"]'
    d["resource_changes"].append(extra)
    r = run("issue", write(tmp_path, d), RUN_URL, SHA)
    assert r.returncode == 0
    assert r.stdout.splitlines()[len(drift.HEADER) + 2 :] == drift.UNSCRUBBABLE
    assert "owner" not in r.stdout.split("### Changes")[1]


@pytest.mark.parametrize(
    "url,sha",
    [("https://evil.example/x", SHA), (RUN_URL + "\n@owner", SHA), (RUN_URL, "abc"), (RUN_URL, SHA + "\n")],
)
def test_the_run_url_and_commit_must_have_their_shapes(tmp_path, url, sha):
    r = run("issue", write(tmp_path, doc("good")), url, sha)
    assert (r.returncode, r.stdout) == (2, "")


def test_a_long_list_is_cut_under_githubs_limit(tmp_path):
    d = doc("good")
    base = next(rc for rc in d["resource_changes"] if rc["address"].endswith("job_failed"))
    for i in range(3000):
        rc = copy.deepcopy(base)
        rc["address"] = f'google_monitoring_alert_policy.by_key["policy-number-{i}"]'
        d["resource_changes"].append(rc)
    body = drift.issue_body(json.dumps(d), RUN_URL, SHA)
    assert len(body) <= drift.MAX_BODY + 200 and "(cut short:" in body


# --- The workflows --------------------------------------------------------------------------------------------------


def wf(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def triggers(w: dict) -> dict:
    return w[True] if True in w else w["on"]  # YAML 1.1 reads `on` as true


def drift_path() -> list[str]:
    """Every script and command the drift path runs: the two jobs, the scheduler and the drift script."""
    apply = wf(APPLY)
    texts = [SCRIPT.read_text(), SCHEDULE.read_text()]
    for job in ("drift", "drift-issue"):
        texts.append(json.dumps(apply["jobs"][job]))
    return texts


def test_the_drift_path_never_applies():
    for text in drift_path():
        assert not re.search(
            r"terraform[^\n]{0,80}\bapply\b(?!\.yml)", text.replace("terraform-apply", "")
        ), text[:80]
        assert "auto-approve" not in text
    apply = wf(APPLY)
    for job in ("drift", "drift-issue"):
        j = apply["jobs"][job]
        assert "environment" not in j  # never waits for, or asks for, the approval
        for step in j["steps"]:
            assert "-out=" not in step.get("run", "") or "drift.tfplan" in step["run"]
    plan_step = json.dumps(apply["jobs"]["drift"])
    # the plan is never saved for an apply: no plans bucket, no upload, the local file deleted
    for word in ("TF_PLANS_BUCKET", "storage.googleapis.com", "uploadType", "gcloud", "curl"):
        assert word not in plan_step
    assert 'rm -f \\"$RUNNER_TEMP/drift.tfplan\\"' in plan_step
    assert "-detailed-exitcode" in plan_step and "-lock=false" in plan_step
    # the plan and apply jobs don't run on a drift check
    assert "!inputs.drift_check" in apply["jobs"]["plan"]["if"]
    assert "!inputs.drift_check" in apply["jobs"]["apply"]["if"]
    assert "inputs.drift_check" in apply["jobs"]["drift"]["if"]
    assert "github.event_name == 'workflow_dispatch'" in apply["jobs"]["drift"]["if"]
    assert "github.ref == 'refs/heads/main'" in apply["jobs"]["drift"]["if"]
    assert apply["jobs"]["drift-issue"]["needs"] == "drift"


def test_permissions_are_least_privilege():
    apply, sched = wf(APPLY), wf(SCHEDULE)
    assert apply["permissions"] == {} and sched["permissions"] == {}
    assert apply["jobs"]["drift"]["permissions"] == {"contents": "read", "id-token": "write"}
    assert apply["jobs"]["drift-issue"]["permissions"] == {"issues": "write"}
    assert sched["jobs"] == {"start": sched["jobs"]["start"]}
    assert sched["jobs"]["start"]["permissions"] == {"actions": "write"}
    # the issue job has no GCP access and no secrets; the scheduler has neither
    for text in (json.dumps(apply["jobs"]["drift-issue"]), SCHEDULE.read_text()):
        assert "secrets." not in text and "google-github-actions" not in text and "id-token" not in text
    # the scheduler starts terraform-apply.yml's drift check on main and nothing else
    run_ = sched["jobs"]["start"]["steps"][0]["run"]
    assert '{"ref": "main", "inputs": {"drift_check": "true"}}' in run_
    assert sched["jobs"]["start"]["env"]["WORKFLOW"] == "terraform-apply.yml"


def test_triggers_concurrency_and_pins():
    sched, apply = wf(SCHEDULE), wf(APPLY)
    assert set(triggers(sched)) == {"schedule", "workflow_dispatch"}
    assert len(triggers(sched)["schedule"]) == 1
    # the plan account's condition has no `schedule`: terraform-apply.yml never runs on one
    assert set(triggers(apply)) == {"push", "workflow_dispatch"}
    assert triggers(apply)["workflow_dispatch"]["inputs"]["drift_check"]["default"] is False
    assert (
        apply["concurrency"]["group"] == "${{ inputs.drift_check && 'terraform-drift' || 'terraform-apply' }}"
    )
    for w in (sched, apply):
        for job in w["jobs"].values():
            for step in job["steps"]:
                if "uses" in step:
                    assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
                assert "${{" not in step.get("run", ""), step.get("name")


def test_the_plan_accounts_condition_is_as_this_design_assumes():
    """If the plan account's condition starts accepting `schedule` (or stops accepting workflow_dispatch), revisit
    the design: terraform-drift.yml exists only because it doesn't."""
    main_tf = (ROOT / "src" / "terraform" / "genesis" / "main.tf").read_text()
    on_main = re.search(r'^\s*on_main\s*=\s*"(.*)"$', main_tf, re.M)[1]
    assert "workflow_dispatch" in on_main and "schedule" not in on_main
    plan_runs = re.search(r"^\s*plan_runs\s*=\s*\[(.*)\]$", main_tf, re.M)[1]
    assert "event_name == 'schedule'" not in main_tf and "local.on_main" in plan_runs


# --- The jobs' scripts, with stand-ins ----------------------------------------------------------------------------

FAKE = {
    "TF_VAR_billing_account": "012345-ABCDEF-6789AB",
    "TF_VAR_owner_email": "Owner.Person@example.org",
    "TF_VAR_ingest_schedule_enabled": "true",
}
LEAKS = [
    "012345-ABCDEF-6789AB",
    "0123456789AB",
    "Owner.Person@example.org",
    "owner.person@example.org",
    "203.0.113.77",
]

# Prints fake secrets as providers do; `plan` exits $FAKE_RC (0, 1 or 2) and writes its -out file.
TERRAFORM = r"""#!/bin/sh
case "$1" in -chdir=*) shift ;; esac
cmd=$1
[ -z "$TF_LOG" ] || { echo "TF_LOG is set" >&2; exit 3; }
[ "$cmd" = show ] || echo "stdout mentions $TF_VAR_owner_email and 203.0.113.77"
echo "Error: bad value $TF_VAR_billing_account" >&2
case "$cmd" in
  init) exit 0 ;;
  plan) for a in "$@"; do case "$a" in -out=*) : > "${a#-out=}" ;; esac; done; exit "$FAKE_RC" ;;
  show) cat "$FAKE_PLAN_JSON"; exit 0 ;;
esac
exit 0
"""

# Records each call; answers the open-issue query with $FAKE_OPEN and the new issue's number with 77.
GH = r"""#!/bin/sh
echo "gh $*" >> "$GH_LOG"
for a in "$@"; do case "$a" in body=@*) cat "${a#body=@}" > "$GH_BODY" ;; esac; done
case "$*" in
  *"issues?labels="*) [ -z "$FAKE_OPEN" ] || echo "$FAKE_OPEN" ;;
  *"labels/terraform-drift"*) [ -n "$FAKE_LABEL" ] || exit 1 ;;
  *"-X POST repos/owner/repo/issues -f"*) echo 77 ;;
esac
exit 0
"""


def _job(name: str) -> dict:
    return wf(APPLY)["jobs"][name]


def _step(job: str, name: str) -> dict:
    return next(s for s in _job(job)["steps"] if s.get("id") == name or s.get("name") == name)


@pytest.fixture
def runner(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, text in (("terraform", TERRAFORM), ("gh", GH)):
        (bindir / name).write_text(text)
        (bindir / name).chmod(0o755)
    for name in ("python3", "cat", "rm", "mkdir", "tr", "head", "sh", "bash", "openssl", "tee", "printf"):
        target = shutil.which(name)
        if target:
            (bindir / name).symlink_to(sys.executable if name == "python3" else target)
    temp = tmp_path / "runner"
    temp.mkdir()
    env = {
        "PATH": str(bindir),
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(temp),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_SHA": SHA,
        "RUN_URL": RUN_URL,
        "GH_LOG": str(tmp_path / "gh.log"),
        "GH_BODY": str(tmp_path / "body.md"),
        "FAKE_PLAN_JSON": str(FIXTURES / "good.json"),
        "TF_LOG": "TRACE",
        "TF_STATE_BUCKET": "a-bucket",
        **{k: str(v) for k, v in wf(APPLY)["env"].items()},
        **FAKE,
    }
    for f in ("output", "summary", "gh.log"):
        (tmp_path / f).write_text("")
    return tmp_path, env


def run_script(script: str, env: dict, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


def outputs(tmp_path: Path) -> dict:
    out, lines = {}, iter((tmp_path / "output").read_text().splitlines())
    for line in lines:
        if "<<" in line:
            k, _, delim = line.partition("<<")
            out[k] = "\n".join(iter(lambda: next(lines), delim))
        else:
            k, _, v = line.partition("=")
            out[k] = v
    return out


def assert_no_leak(*texts: str):
    for text in texts:
        for form in LEAKS:
            assert form not in text, f"leaked {form!r}"


@pytest.mark.parametrize(
    "rc,plan_json,verdict",
    [("0", None, "none"), ("2", None, "drift"), ("2", "revision-only", "revision-only"), ("1", None, None)],
)
def test_the_plan_step_handles_each_exit_code(runner, rc, plan_json, verdict):
    tmp_path, env = runner
    if plan_json:
        (tmp_path / "rev.json").write_text(json.dumps(_revision_only()))
        env = {**env, "FAKE_PLAN_JSON": str(tmp_path / "rev.json")}
    r = run_script(_step("drift", "plan")["run"], {**env, "FAKE_RC": rc})
    out = outputs(tmp_path)
    summary = (tmp_path / "summary").read_text()
    assert_no_leak(r.stdout, r.stderr, json.dumps(out), summary)
    assert out.get("verdict") == verdict
    assert not [p for p in (tmp_path / "runner").iterdir()]  # plan, JSON, body and logs: all deleted
    if verdict is None:
        assert r.returncode == 1
        assert "terraform plan failed" in r.stdout and "couldn't plan main" in r.stdout
        assert "body" not in out
    else:
        assert r.returncode == 0
    if verdict == "drift":
        assert out["body"] == drift.issue_body((FIXTURES / "good.json").read_text(), RUN_URL, SHA).rstrip(
            "\n"
        )
        assert "`create` `google_monitoring_alert_policy.job_failed`" in summary
    if verdict == "none":
        assert "body" not in out and "No drift: main matches" in summary
    if verdict == "revision-only":
        assert "body" not in out and "only a deploy's revision name" in summary


def test_the_plan_step_fails_when_the_plan_cant_be_judged(runner, tmp_path):
    tmp, env = runner
    bad = tmp_path / "bad.json"
    bad.write_text('{"format_version": "1.2", "resource_changes": "x", "variables": {}}')
    r = run_script(_step("drift", "plan")["run"], {**env, "FAKE_RC": "2", "FAKE_PLAN_JSON": str(bad)})
    assert r.returncode == 1 and "Couldn't tell whether the plan is drift" in r.stdout
    assert "verdict" not in outputs(tmp)


ISSUE = "Open, update or close the drift issue"


@pytest.mark.parametrize(
    "verdict,open_,label,rc,calls",
    [
        ("drift", "", "", 1, ["labels -f name=terraform-drift", "-X POST repos/owner/repo/issues -f title="]),
        ("drift", "", "yes", 1, ["-X POST repos/owner/repo/issues -f title="]),
        ("drift", "12", "", 1, ["-X PATCH repos/owner/repo/issues/12 -F body=@", "issues/12/comments"]),
        (
            "none",
            "12",
            "",
            0,
            ["issues/12/comments -f body=No drift", "-X PATCH repos/owner/repo/issues/12 -f state=closed"],
        ),
        ("none", "", "", 0, []),
        (
            "revision-only",
            "12",
            "",
            0,
            [
                "issues/12/comments -f body=No drift as of " + RUN_URL + " (only a deploy's revision name",
                "state=closed",
            ],
        ),
        ("revision-only", "", "", 0, []),
        ("bogus", "", "", 1, []),
    ],
)
def test_the_issue_job(runner, verdict, open_, label, rc, calls):
    tmp_path, env = runner
    body = drift.issue_body((FIXTURES / "good.json").read_text(), RUN_URL, SHA).rstrip("\n")
    e = {**env, "VERDICT": verdict, "BODY": body if verdict == "drift" else "", "FAKE_OPEN": open_,
         "FAKE_LABEL": label, "LABEL": "terraform-drift"}  # fmt: skip
    r = run_script(_step("drift-issue", ISSUE)["run"], e)
    assert r.returncode == rc, r.stderr
    log = (tmp_path / "gh.log").read_text().splitlines()
    writes = [line for line in log if " -X " in line]
    for c in calls:
        assert any(c in line for line in log), (c, log)
    if verdict == "drift":
        assert (tmp_path / "body.md").read_text().rstrip("\n") == body
        assert ("#77" if not open_ else f"#{open_}") in r.stdout
        assert "Nothing was applied" in r.stdout
        assert not any("state=closed" in line for line in log)
    else:
        assert not any("-X POST repos/owner/repo/issues -f" in line for line in log)
        assert not (tmp_path / "body.md").exists()
    if not open_ and verdict != "drift":
        assert writes == []


def test_a_dropped_body_gives_a_fixed_one(runner):
    tmp_path, env = runner
    e = {
        **env,
        "VERDICT": "drift",
        "BODY": "",
        "FAKE_OPEN": "",
        "FAKE_LABEL": "yes",
        "LABEL": "terraform-drift",
    }
    assert run_script(_step("drift-issue", ISSUE)["run"], e).returncode == 1
    text = (tmp_path / "body.md").read_text()
    assert text.startswith(drift.MARKER) and RUN_URL in text and "`" not in text
