"""The admin's three secrets are filled from CI only (docs/admin/README.md, "Deploying"): .github/workflows/
admin-secrets.yml, on main, by hand, in the terraform-apply environment, signed in as registry-coffee-admin-secrets.

- Genesis (src/terraform/genesis/admin_secrets.tf) makes that account, its own pool and provider, pinned to this one
  workflow file on main, dispatched, in its environment; the main root grants it version adder and metadata viewer on
  the three secrets only (tests/test_admin_terraform.py).
- The workflow refuses off main and in an unprotected environment, before anything signs in; it generates the session
  secret, takes the enrollment token and the Hugging Face token from the environment, keeps any secret that already has an enabled version unless `rotate` names it, and never prints,
  passes as an argument or leaves on disk a value or the access token.

The end-to-end tests run the step's script as written, with stand-ins for curl (Secret Manager) and gh.
"""

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github/workflows/admin-secrets.yml"
GENESIS = ROOT / "src/terraform/genesis"
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
RESOURCE = re.compile(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', re.M | re.S)
SECRETS = ("ADMIN_SESSION_SECRET", "ADMIN_ENROLL_TOKEN", "ADMIN_HF_TOKEN")
GATE = "Main only, the environment protected; derive the provider and account"
FILL = "Add a version to each empty secret, or the one to rotate"
HF = "hf_" + "x" * 34  # invented
ENROLL = "owner-made-enrollment-token-0123456789abcdef"  # invented, 44 characters


def _wf() -> dict:
    return yaml.safe_load(WF.read_text())


def _steps() -> dict[str, dict]:
    return {s.get("name") or s.get("id") or s["uses"]: s for s in _wf()["jobs"]["fill"]["steps"]}


def _code(path: Path) -> str:
    return "\n".join(line.split("#")[0].rstrip() for line in path.read_text().splitlines())


def _terms(body: str) -> list[str]:
    m = re.search(r'attribute_condition = join\(" && ", \[(.*?)\]\)', body, re.S)
    assert m
    return [t.strip().rstrip(",") for t in m.group(1).strip().splitlines()]


# --- Genesis: who may sign in ------------------------------------------------------------------------------------


def test_the_account_signs_in_only_from_this_workflow_on_main_by_hand_in_its_environment():
    code = _code(GENESIS / "admin_secrets.tf")
    res = {f"{k}.{n}": b for k, n, b in RESOURCE.findall(code)}
    assert set(res) == {
        "google_service_account.admin_secrets",
        "google_iam_workload_identity_pool.admin_secrets",
        "google_iam_workload_identity_pool_provider.admin_secrets",
        "google_service_account_iam_member.admin_secrets_from_github",
    }
    assert 'account_id   = "${var.service}-admin-secrets"' in res["google_service_account.admin_secrets"]
    assert (
        'workload_identity_pool_id = "github-admin-secrets"'
        in res["google_iam_workload_identity_pool.admin_secrets"]
    )
    assert 'admin_secrets_workflow = "${local.workflows}/admin-secrets.yml@refs/heads/main"' in code
    assert _terms(res["google_iam_workload_identity_pool_provider.admin_secrets"]) == [
        "local.repo_claims",
        "local.on_main_by_hand",
        "\"assertion.workflow_ref == '${local.admin_secrets_workflow}'\"",
        "\"assertion.job_workflow_ref == '${local.admin_secrets_workflow}'\"",
        "\"assertion.environment == '${local.admin_secrets_environment}'\"",
    ]
    grant = res["google_service_account_iam_member.admin_secrets_from_github"]
    assert "service_account_id = google_service_account.admin_secrets.name" in grant
    assert 'role               = "roles/iam.workloadIdentityUser"' in grant
    assert "google_iam_workload_identity_pool.admin_secrets.name" in grant
    # Not the deploy account's pool, and nothing else in genesis grants this account anything.
    assert "google_iam_workload_identity_pool.github" not in code
    others = "\n".join(_code(p) for p in GENESIS.glob("*.tf") if p.name != "admin_secrets.tf")
    assert "admin_secrets" not in others and "admin-secrets" not in others
    # In the code, not a variable: tests/test_genesis.py, test_a_wrong_genesis_plan_names_every_line_it_gets_wrong.
    default = re.search(r'admin_secrets_environment = "([^"]+)"', code)
    assert default and default.group(1) == _wf()["jobs"]["fill"]["environment"] == "terraform-apply"


def test_genesis_checks_the_new_account_and_provider_after_applying():
    wf = yaml.safe_load((ROOT / ".github/workflows/bootstrap-genesis.yml").read_text())
    run = next(
        s["run"]
        for s in wf["jobs"]["apply"]["steps"]
        if s.get("name") == "Check the approved plan, then apply it"
    )
    assert "registry-coffee-admin-secrets" in run and "github-admin-secrets" in run


# --- The workflow -------------------------------------------------------------------------------------------------


def test_dispatch_only_from_main_with_least_permissions_in_its_environment():
    wf = _wf()
    on = wf.get("on", wf.get(True))
    assert set(on) == {"workflow_dispatch"}
    assert on["workflow_dispatch"]["inputs"]["rotate"]["options"] == ["none", *SECRETS]
    assert on["workflow_dispatch"]["inputs"]["rotate"]["default"] == "none"
    assert wf["permissions"] == {}
    assert list(wf["jobs"]) == ["fill"]
    job = wf["jobs"]["fill"]
    assert job["environment"] == "terraform-apply"
    assert job["permissions"] == {"contents": "read", "actions": "read", "id-token": "write"}
    assert list(_steps())[0] == GATE  # before anything signs in
    uses = [s["uses"] for s in job["steps"] if "uses" in s]
    assert uses and all(PINNED.match(u) for u in uses), uses


def test_no_line_prints_a_value_or_the_token():
    text = WF.read_text()
    # GitHub secrets only in the fill step's env, never interpolated into a script
    used = [re.findall(r"secrets\.(\w+)", e) for e in re.findall(r"\$\{\{(.*?)\}\}", text)]
    assert [u for u in used if u] == [["HF_READ_TOKEN", "HF_TOKEN"], ["ADMIN_ENROLL_TOKEN"]]
    fill = _steps()[FILL]
    assert set(fill["env"]) == {"TOKEN", "ROTATE", "HF_IN", "ENROLL_IN"}
    for s in _wf()["jobs"]["fill"]["steps"]:
        run = s.get("run") or ""
        assert "${{" not in run  # inputs and secrets reach scripts through env only
        assert "set -x" not in run and "set -euxo" not in run
        for line in run.splitlines():
            # a value reaches echo or printf only to be piped into add (curl's stdin) or the 0600 header file
            if re.search(r"\b(echo|printf)\s[^|;&]*\$\{?(HF_IN|ENROLL_IN|TOKEN)\b", line):
                assert "| add" in line or '> "$work/auth.hdr"' in line, line
        assert 'Bearer $TOKEN" ' not in run and '-H "Authorization' not in run


# --- Running the scripts ------------------------------------------------------------------------------------------

# Every external command the fill step runs is first in the PATH as this: it records its arguments, then runs the real
# one (or, for curl, the stand-in below).
SPY = r"""#!/usr/bin/env bash
printf '%s\n' "NAME $*" >> "$FAKE/args"
exec REAL "$@"
"""
SPIED = ("jq", "base64", "python3", "mktemp", "shred", "find")

FAKE_CURL = r"""#!/usr/bin/env bash
# Secret Manager, for the tests: $FAKE/<secret>.versions (one state per line), payloads in $FAKE/<secret>.N.
# As curl does, an HTTP error (FAKE_403: a secret whose add is refused) fails only with --fail; FAKE_STALE: the list
# never shows a version just added.
set -euo pipefail
printf '%s\n' "curl $*" >> "$FAKE/args"
fail=""; for a in "$@"; do [ "$a" != --fail ] || fail=1; done
out=""; data=""; url=""; hdr=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift 2 ;;
    -H) [[ "$2" == @* ]] && hdr=${2#@}; shift 2 ;;
    --data-binary) data=$2; shift 2 ;;
    --max-time) shift 2 ;;
    -*) shift ;;
    *) url=$1; shift ;;
  esac
done
grep -q '^Authorization: Bearer ya29.fake$' "$hdr"
stat -c '%a' "$hdr" >> "$FAKE/modes"
case "$url" in
  */secrets/*/versions\?pageSize=100)
    s=${url%/versions*}; s=${s##*/}; touch "$FAKE/$s.versions"
    jq -Rn '{versions: [inputs | select(length > 0)] | to_entries
      | map({name: "projects/1/secrets/x/versions/\(.key + 1)", state: .value}) | reverse}' < "$FAKE/$s.versions" > "$out" ;;
  */secrets/*:addVersion)
    [ "$data" = @- ]
    s=${url%:addVersion}; s=${s##*/}; touch "$FAKE/$s.versions"
    if [ "${FAKE_403:-}" = "$s" ]; then
      cat > /dev/null; [ -z "$fail" ] || exit 22
      echo '{"error": {"code": 403}}' > "$out"; exit 0
    fi
    n=$(( $(wc -l < "$FAKE/$s.versions") + 1 ))
    jq -er '.payload.data' > "$FAKE/$s.$n"
    [ -n "${FAKE_STALE:-}" ] || echo ENABLED >> "$FAKE/$s.versions"
    echo '{"name": "projects/1/secrets/x/versions/1", "state": "ENABLED"}' > "$out" ;;
  *) exit 22 ;;
esac
"""

PROTECTED = {
    "can_admins_bypass": False,
    "deployment_branch_policy": {"custom_branch_policies": True, "protected_branches": False},
    "protection_rules": [
        {"type": "required_reviewers", "prevent_self_review": True,
         "reviewers": [{"type": "User", "reviewer": {"login": "jtouleyrou"}}]},
    ],
}  # fmt: skip

FAKE_GH = r"""#!/usr/bin/env bash
# gh api, for the tests: the environment's settings from $FAKE/env.json, its branch policies from $FAKE/branches.
set -euo pipefail
[ "$1" = api ]
case "$2" in
  */deployment-branch-policies) cat "$FAKE/branches" ;;
  */environments/*) cat "$FAKE/env.json" ;;
  *) exit 1 ;;
esac
"""


@pytest.fixture
def secret_tools(tmp_path):
    import json

    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("curl", FAKE_CURL), ("gh", FAKE_GH)):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    for name in SPIED:
        (bindir / name).write_text(SPY.replace("NAME", name).replace("REAL", shutil.which(name)))
        (bindir / name).chmod(0o755)
    (tmp_path / "rt").mkdir()
    (tmp_path / "tmp").mkdir()
    (tmp_path / "summary").write_text("")
    (tmp_path / "env.json").write_text(json.dumps(PROTECTED))
    (tmp_path / "branches").write_text("branch:main\n")
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "FAKE": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path / "rt"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_REPOSITORY": "jtouley/coffee-data-tracker",
        **{k: str(v) for k, v in _wf()["jobs"]["fill"]["env"].items()},
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path / "tmp"),
    }
    return tmp_path, env


def _run(script: str, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-e", "-c", script], env=env, cwd=cwd, capture_output=True, text=True)


def _fill(env: dict, tmp: Path, rotate: str = "none", hf: str = HF, enroll: str = ENROLL, **extra):
    run = _steps()[FILL]["run"]
    return _run(
        run, {**env, "TOKEN": "ya29.fake", "ROTATE": rotate, "HF_IN": hf, "ENROLL_IN": enroll, **extra}, tmp
    )


def _value(tmp: Path, secret: str, n: int) -> str:
    return base64.b64decode((tmp / f"{secret}.{n}").read_text()).decode()


def _gate(env: dict, tmp: Path, **extra) -> subprocess.CompletedProcess:
    base = {
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "ROTATE": "none",
        "GH_TOKEN": "x",
        "PLAN_PROVIDER": "projects/123456/locations/global/workloadIdentityPools/github-tf-plan/providers/github",
    }
    return _run(_steps()[GATE]["run"], {**env, **base, **extra}, tmp)


def test_the_gate_derives_the_provider_on_main(secret_tools):
    tmp, env = secret_tools
    r = _gate(env, tmp)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp / "out").read_text().splitlines() == [
        "provider=projects/123456/locations/global/workloadIdentityPools/github-admin-secrets/providers/github",
        "account=registry-coffee-admin-secrets@coffee-data-tracker.iam.gserviceaccount.com",
    ]


@pytest.mark.parametrize(
    "extra",
    [
        {"GITHUB_REF": "refs/heads/feature"},
        {"GITHUB_EVENT_NAME": "push"},
        {"ROTATE": "all"},
        {"PLAN_PROVIDER": ""},
    ],
    ids=["branch", "event", "rotate", "no-genesis"],
)
def test_the_gate_refuses(secret_tools, extra):
    tmp, env = secret_tools
    r = _gate(env, tmp, **extra)
    assert r.returncode == 1 and "Nothing was done" in r.stdout
    assert not (tmp / "out").exists()


@pytest.mark.parametrize(
    "change",
    ["bypass", "no-reviewer", "self-review", "other-reviewer", "branches"],
)
def test_the_gate_refuses_an_environment_not_protected_as_expected(secret_tools, change):
    import json

    tmp, env = secret_tools
    doc = json.loads(json.dumps(PROTECTED))
    if change == "bypass":
        doc["can_admins_bypass"] = True
    elif change == "no-reviewer":
        doc["protection_rules"] = []
    elif change == "self-review":
        doc["protection_rules"][0]["prevent_self_review"] = False
    elif change == "other-reviewer":
        doc["protection_rules"][0]["reviewers"][0]["reviewer"]["login"] = "someone"
    else:
        (tmp / "branches").write_text("branch:main,branch:dev\n")
    (tmp / "env.json").write_text(json.dumps(doc))
    r = _gate(env, tmp)
    assert r.returncode == 1 and "isn't protected as expected" in r.stdout
    assert not (tmp / "out").exists()


def _never_shown(r: subprocess.CompletedProcess, tmp: Path, *values: str) -> None:
    shown = r.stdout + r.stderr + (tmp / "summary").read_text() + (tmp / "args").read_text()
    for v in (*values, "ya29.fake"):
        assert v not in shown
    assert list((tmp / "rt").iterdir()) == []  # nothing left behind
    # Nor written anywhere else: only the stand-in's own record of a payload (base64) may hold one.
    left = [p for p in tmp.rglob("*") if p.is_file() and p.parent.name != "bin"]
    for f in (p for p in left if not re.fullmatch(r"ADMIN_\w+\.\d+", p.name)):
        assert not any(v in f.read_text() for v in (*values, "ya29.fake")), f
    modes = tmp / "modes"
    assert not modes.exists() or set(modes.read_text().split()) == {"600"}  # the token's header file
    assert not modes.exists() or "shred -u" in (tmp / "args").read_text()


def test_fills_the_three_empty_secrets_then_keeps_them(secret_tools):
    tmp, env = secret_tools
    r = _fill(env, tmp)
    assert r.returncode == 0, r.stdout + r.stderr
    session, enroll, hf = (_value(tmp, s, 1) for s in SECRETS)
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", session) and enroll == ENROLL and hf == HF
    assert [ln for ln in r.stdout.splitlines() if ln.startswith("ADMIN_")] == [
        "ADMIN_SESSION_SECRET: added a version (generated here)",
        "ADMIN_ENROLL_TOKEN: added a version (from the environment's ADMIN_ENROLL_TOKEN)",
        "ADMIN_HF_TOKEN: added a version (from the repository's Hugging Face token)",
    ]
    _never_shown(r, tmp, session, enroll, hf)

    # Again: every secret holds an enabled version, so nothing is written, and neither token is needed.
    r = _fill(env, tmp, hf="", enroll="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [ln for ln in r.stdout.splitlines() if ln.startswith("ADMIN_")] == [
        f"{s}: kept (its newest version is enabled)" for s in SECRETS
    ]
    assert not any((tmp / f"{s}.2").exists() for s in SECRETS)


def test_rotate_adds_a_version_to_that_secret_only(secret_tools):
    tmp, env = secret_tools
    for s in SECRETS:
        (tmp / f"{s}.versions").write_text("ENABLED\n")
    r = _fill(env, tmp, rotate="ADMIN_SESSION_SECRET", hf="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp / "ADMIN_SESSION_SECRET.2").exists()
    assert not (tmp / "ADMIN_ENROLL_TOKEN.2").exists() and not (tmp / "ADMIN_HF_TOKEN.2").exists()
    _never_shown(r, tmp, _value(tmp, "ADMIN_SESSION_SECRET", 2))


@pytest.mark.parametrize(
    "states", ["DISABLED\nDESTROYED\n", "ENABLED\nDISABLED\n"], ids=["none", "newest-disabled"]
)
def test_a_secret_whose_newest_version_isnt_enabled_is_filled(secret_tools, states):
    """The service reads `latest`, the newest version whatever its state: an older enabled one doesn't help it."""
    tmp, env = secret_tools
    (tmp / "ADMIN_SESSION_SECRET.versions").write_text(states)
    (tmp / "ADMIN_ENROLL_TOKEN.versions").write_text("ENABLED\n")
    (tmp / "ADMIN_HF_TOKEN.versions").write_text("ENABLED\n")
    r = _fill(env, tmp, hf="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp / "ADMIN_SESSION_SECRET.3").exists()


@pytest.mark.parametrize(
    ("hf", "enroll", "message"),
    [
        ("", ENROLL, "set the repository's HF_TOKEN secret"),
        ("not-a-token", ENROLL, "isn't a Hugging Face token"),
        (HF, "", "set the ADMIN_ENROLL_TOKEN secret of the terraform-apply environment"),
        (HF, "short", "32 or more characters"),
        (HF, "with a space " + "x" * 32, "32 or more characters"),
    ],
    ids=["hf-missing", "hf-malformed", "enroll-missing", "enroll-short", "enroll-space"],
)
def test_refuses_before_writing_anything(secret_tools, hf, enroll, message):
    tmp, env = secret_tools
    r = _fill(env, tmp, hf=hf, enroll=enroll)
    assert r.returncode == 1 and message in r.stdout and "Nothing was written" in r.stdout
    assert not list(tmp.glob("ADMIN_*.1"))
    _never_shown(r, tmp, *(v for v in (hf, enroll) if len(v) > 8))


def test_a_version_list_that_lags_behind_the_adds_fails_nothing(secret_tools):
    """Secret Manager's list of versions is eventually consistent: a version just added may not be in it yet."""
    tmp, env = secret_tools
    r = _fill(env, tmp, FAKE_STALE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert all((tmp / f"{s}.1").exists() for s in SECRETS)
    _never_shown(r, tmp, _value(tmp, "ADMIN_SESSION_SECRET", 1), ENROLL, HF)


def test_a_refused_add_stops_the_run_and_the_next_run_finishes(secret_tools):
    tmp, env = secret_tools
    r = _fill(env, tmp, FAKE_403="ADMIN_ENROLL_TOKEN")
    assert r.returncode != 0
    assert "ADMIN_SESSION_SECRET: added" in r.stdout and "ADMIN_ENROLL_TOKEN: added" not in r.stdout
    assert (tmp / "summary").read_text() == ""  # never says all three are filled
    _never_shown(r, tmp, _value(tmp, "ADMIN_SESSION_SECRET", 1), ENROLL, HF)

    r = _fill(env, tmp)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ADMIN_SESSION_SECRET: kept" in r.stdout
    assert _value(tmp, "ADMIN_ENROLL_TOKEN", 1) == ENROLL and _value(tmp, "ADMIN_HF_TOKEN", 1) == HF
