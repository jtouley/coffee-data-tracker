"""The Play upload key lives in Secret Manager only (android/README.md, "GitHub releases").

- Terraform: one empty secret (no version resource) and two accounts with secret-level grants (src/terraform/play.tf);
  their sign-ins are the genesis root's, each in its own pool and pinned to one workflow file on main, dispatched
  (src/terraform/genesis/play.tf). Neither uses the deploy account's `github` pool.
- play-upload-key.yml runs from main only, refuses when a version exists, prints only the certificate's fingerprint,
  and leaves no file behind. android.yml's sign job reads the key from the secret and signs as before; no workflow
  reads the old PLAY_* secrets.
- Both workflows' actions are pinned by commit, and no step prints a secret.

The end-to-end tests run both steps' scripts as written with the runner's real keytool, openssl and jarsigner and a
stand-in for curl that plays Secret Manager.
"""

import base64
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
KEYGEN = WORKFLOWS / "play-upload-key.yml"
ANDROID = WORKFLOWS / "android.yml"
TF = ROOT / "src/terraform"
OLD_SECRETS = ("PLAY_UPLOAD_KEYSTORE_BASE64", "PLAY_UPLOAD_ALIAS", "PLAY_STORE_PASSWORD", "PLAY_KEY_PASSWORD")
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
RESOURCE = re.compile(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', re.M | re.S)


def _wf(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _on(wf: dict) -> dict:
    return wf.get("on", wf.get(True))  # PyYAML reads a bare `on` key as True


def _steps(path: Path, job: str) -> dict[str, dict]:
    return {s.get("name") or s.get("id") or s["uses"]: s for s in _wf(path)["jobs"][job]["steps"]}


def _code(path: Path) -> str:
    return "\n".join(line.split("#")[0].rstrip() for line in path.read_text().splitlines())


def _resources(path: Path) -> dict[str, str]:
    return {f"{kind}.{name}": body for kind, name, body in RESOURCE.findall(_code(path))}


# --- Terraform --------------------------------------------------------------------------------------------------


def test_the_secret_is_empty_and_each_account_is_granted_on_it_alone():
    res = _resources(TF / "play.tf")
    assert set(res) == {
        "google_secret_manager_secret.play_upload",
        "google_service_account.play_keygen",
        "google_service_account.play_sign",
        "google_secret_manager_secret_iam_member.play_keygen",
        "google_secret_manager_secret_iam_member.play_sign",
    }
    assert 'secret_id = "play-upload-keystore"' in res["google_secret_manager_secret.play_upload"]
    # no version anywhere in the main root: values never go through Terraform or its state
    assert not [p for p in TF.glob("*.tf") if "google_secret_manager_secret_version" in _code(p)]
    keygen = res["google_secret_manager_secret_iam_member.play_keygen"]
    assert sorted(re.findall(r'"(roles/[^"]+)"', keygen)) == [
        "roles/secretmanager.secretVersionAdder",
        "roles/secretmanager.viewer",
    ]
    sign = res["google_secret_manager_secret_iam_member.play_sign"]
    assert re.findall(r'"(roles/[^"]+)"', sign) == ["roles/secretmanager.secretAccessor"]
    for body, account in ((keygen, "play_keygen"), (sign, "play_sign")):
        assert "secret_id = google_secret_manager_secret.play_upload.id" in body
        assert f'member    = "serviceAccount:${{google_service_account.{account}.email}}"' in body
    # nothing project-wide for either account, in any file of the main root
    for p in TF.glob("*.tf"):
        for addr, body in _resources(p).items():
            if addr.startswith(("google_project_iam_", "google_service_account_iam_")):
                assert "play_" not in body, addr


def _terms(body: str) -> list[str]:
    m = re.search(r'attribute_condition = join\(" && ", \[(.*?)\]\)', body, re.S)
    assert m
    return [t.strip().rstrip(",") for t in m.group(1).strip().splitlines()]


def test_each_play_account_signs_in_only_from_its_own_workflow_on_main_by_hand():
    genesis = TF / "genesis"
    res = _resources(genesis / "play.tf")
    play = _code(genesis / "play.tf")
    assert 'keygen = "${local.workflows}/play-upload-key.yml@refs/heads/main"' in play
    assert 'sign   = "${local.workflows}/android.yml@refs/heads/main"' in play
    assert (
        "on_main_by_hand = \"assertion.ref == 'refs/heads/main' && assertion.event_name == 'workflow_dispatch'\""
        in play
    )
    for who in ("keygen", "sign"):
        pool = res[f"google_iam_workload_identity_pool.play_{who}"]
        assert f'workload_identity_pool_id = "github-play-{who}"' in pool
        terms = _terms(res[f"google_iam_workload_identity_pool_provider.play_{who}"])
        assert terms[:4] == [
            "local.repo_claims",
            "local.on_main_by_hand",
            f"\"assertion.workflow_ref == '${{local.play_workflows.{who}}}'\"",
            f"\"assertion.job_workflow_ref == '${{local.play_workflows.{who}}}'\"",
        ]
        grant = res[f"google_service_account_iam_member.play_{who}_from_github"]
        assert f"service_account_id = local.play_accounts.{who}" in grant
        assert f"google_iam_workload_identity_pool.play_{who}.name" in grant
        assert "attribute.repository_id/${var.github_repository_id}" in grant
    # only the sign job of android.yml: the internal job also holds id-token: write
    assert _terms(res["google_iam_workload_identity_pool_provider.play_sign"])[4:] == [
        "\"assertion.environment == '${var.play_sign_environment}'\""
    ]
    assert len(_terms(res["google_iam_workload_identity_pool_provider.play_keygen"])) == 4
    # Not the deploy account's pool, where any provider's identity may act as the deploy account.
    assert "google_iam_workload_identity_pool.github" not in play
    assert 'workload_identity_pool_id = "github"' not in play
    assert "pull_request" not in play and "startsWith" not in play


def test_the_sign_environment_is_the_sign_jobs():
    default = re.search(
        r'variable "play_sign_environment" \{.*?default\s*=\s*"([^"]+)"',
        (TF / "genesis/variables.tf").read_text(),
        re.S,
    )
    assert default and default.group(1) == _wf(ANDROID)["jobs"]["sign"]["environment"] == "play-upload"
    jobs = _wf(ANDROID)["jobs"]
    assert [j for j, v in jobs.items() if v.get("environment") == "play-upload"] == ["sign"]
    assert {j for j, v in jobs.items() if (v.get("permissions") or {}).get("id-token") == "write"} == {
        "sign",
        "internal",
    }


def test_genesis_preflight_checks_the_play_accounts_exist():
    run = _steps(WORKFLOWS / "bootstrap-genesis.yml", "plan")["The eleven objects genesis grants on exist"][
        "run"
    ]
    assert "play-keygen play-sign" in run


# --- Workflows --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [KEYGEN, ANDROID], ids=lambda p: p.name)
def test_every_action_is_pinned_by_commit(path):
    uses = [s["uses"] for job in _wf(path)["jobs"].values() for s in job.get("steps") or [] if "uses" in s]
    assert uses and all(PINNED.match(u) for u in uses), uses


def test_no_workflow_reads_the_old_play_secrets():
    for p in WORKFLOWS.glob("*.y*ml"):
        text = p.read_text()
        assert not [s for s in OLD_SECRETS if s in text], p.name


@pytest.mark.parametrize("path", [KEYGEN, ANDROID], ids=lambda p: p.name)
def test_no_step_prints_a_secret(path):
    text = path.read_text()
    assert "secrets." not in text  # the key is in Secret Manager; these workflows read no GitHub secret
    for job in _wf(path)["jobs"].values():
        for s in job.get("steps") or []:
            run = s.get("run") or ""
            assert "set -x" not in run and "set -euxo" not in run
            for line in run.splitlines():
                if re.search(r"\b(echo|printf)\b", line) and re.search(
                    r"STORE_PASS|KEY_PASS|keystore_b64", line
                ):
                    assert "::add-mask::" in line, line
            # the token reaches curl only through a header file
            assert 'Bearer $TOKEN" ' not in run and '-H "Authorization' not in run


def test_the_keygen_workflow_is_dispatch_only_with_least_permissions():
    wf = _wf(KEYGEN)
    assert set(_on(wf)) == {"workflow_dispatch"}
    assert wf["permissions"] == {}
    assert list(wf["jobs"]) == ["keygen"]
    assert wf["jobs"]["keygen"]["permissions"] == {"contents": "read", "id-token": "write"}
    names = list(_steps(KEYGEN, "keygen"))
    assert names[0] == "Main only; derive the provider and account"  # before anything signs in
    run = _steps(KEYGEN, "keygen")["Generate the upload key and store it as the secret's only version"]["run"]
    for flag in ("-storetype PKCS12", "-alias upload", "-keyalg RSA", "-keysize 4096", "-validity 10000"):
        assert flag in run
    assert "openssl rand -hex 32" in run and "set -euo pipefail" in run and "shred -u" in run


def test_the_sign_job_still_runs_only_on_main_by_hand():
    sign = _wf(ANDROID)["jobs"]["sign"]
    assert (
        sign["if"]
        == "github.event_name == 'workflow_dispatch' && inputs.sign && github.ref == 'refs/heads/main'"
    )
    assert sign["permissions"] == {"contents": "read", "id-token": "write"}


# --- Running the scripts ----------------------------------------------------------------------------------------

FAKE_CURL = r"""#!/usr/bin/env bash
# Secret Manager, for the tests: versions in $FAKE/versions (one state per line), payloads in $FAKE/payload.N.
set -euo pipefail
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
printf '%s\n' "$*" >> "$FAKE/args"
grep -q '^Authorization: Bearer ya29.fake$' "$hdr"
touch "$FAKE/versions"
case "$url" in
  */versions\?pageSize=100)
    jq -Rn '{versions: [inputs | select(length > 0) | {state: .}]}' < "$FAKE/versions" > "$out" ;;
  *:addVersion)
    [ "$data" = @- ]
    n=$(( $(wc -l < "$FAKE/versions") + 1 ))
    jq -er '.payload.data' > "$FAKE/payload.$n"
    echo ENABLED >> "$FAKE/versions"
    [ -z "${FAKE_RACE:-}" ] || echo ENABLED >> "$FAKE/versions"
    echo '{"state": "ENABLED"}' > "$out" ;;
  */versions/latest:access)
    n=$(wc -l < "$FAKE/versions")
    jq -n --rawfile d "$FAKE/payload.$n" '{payload: {data: ($d | rtrimstr("\n"))}}' > "$out" ;;
  *) exit 22 ;;
esac
"""

needs_java = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("keytool", "jarsigner", "openssl", "jq", "shred", "zip")),
    reason="needs keytool, jarsigner, openssl, jq, shred and zip",
)


@pytest.fixture
def fake(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "curl").write_text(FAKE_CURL)
    (bindir / "curl").chmod(0o755)
    (tmp_path / "rt").mkdir()
    (tmp_path / "summary").write_text("")
    java = Path(os.path.realpath(shutil.which("keytool") or "/usr/bin/keytool")).parent.parent
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "FAKE": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path / "rt"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "JAVA_HOME_17_X64": str(java),
        "PROJECT": "coffee-data-tracker",
        "SECRET": "play-upload-keystore",
        "TOKEN": "ya29.fake",
        "HOME": str(tmp_path),
    }
    return tmp_path, env


def _run(script: str, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-e", "-c", script], env=env, cwd=cwd, capture_output=True, text=True)


GENERATE = "Generate the upload key and store it as the secret's only version"


@pytest.mark.parametrize(
    ("ref", "event"), [("refs/heads/feature", "workflow_dispatch"), ("refs/pull/1/merge", "pull_request")]
)
def test_the_keygen_workflow_refuses_off_main(fake, ref, event):
    tmp, env = fake
    gate = _steps(KEYGEN, "keygen")["Main only; derive the provider and account"]["run"]
    env = {**env, "GITHUB_REF": ref, "GITHUB_EVENT_NAME": event, "PLAN_PROVIDER": "projects/123/locations/x"}
    r = _run(gate, env, tmp)
    assert r.returncode == 1 and "Nothing was done" in r.stdout
    assert not (tmp / "out").exists()


def test_the_keygen_gate_derives_the_provider_on_main(fake):
    tmp, env = fake
    gate = _steps(KEYGEN, "keygen")["Main only; derive the provider and account"]["run"]
    env = {
        **env,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "PLAN_PROVIDER": "projects/123456/locations/global/workloadIdentityPools/github-tf-plan/providers/github",
    }
    assert _run(gate, env, tmp).returncode == 0
    assert (tmp / "out").read_text().splitlines() == [
        "provider=projects/123456/locations/global/workloadIdentityPools/github-play-keygen/providers/github",
        "account=registry-coffee-play-keygen@coffee-data-tracker.iam.gserviceaccount.com",
    ]
    r = _run(gate, {**env, "PLAN_PROVIDER": ""}, tmp)
    assert r.returncode == 1


def _fingerprint(keystore: Path, password: str) -> str:
    out = subprocess.run(
        ["keytool", "-list", "-v", "-storetype", "PKCS12", "-keystore", str(keystore), "-alias", "upload",
         "-storepass:env", "P"],
        env={**os.environ, "P": password}, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    return re.search(r"SHA256: ([0-9A-F:]+)", out).group(1)


@needs_java
def test_keygen_then_sign_end_to_end(fake):
    tmp, env = fake
    r = _run(_steps(KEYGEN, "keygen")[GENERATE]["run"], env, tmp)
    assert r.returncode == 0, r.stdout + r.stderr
    payload = json.loads(base64.b64decode((tmp / "payload.1").read_text()))
    assert set(payload) == {"keystore_b64", "alias", "password"} and payload["alias"] == "upload"
    password = payload["password"]
    assert re.fullmatch(r"[0-9a-f]{64}", password)  # 32 random bytes
    # the password appears only in the mask command; the keystore never
    assert (r.stdout + r.stderr).replace(f"::add-mask::{password}", "").count(password) == 0
    assert payload["keystore_b64"] not in r.stdout + r.stderr
    assert password not in (tmp / "args").read_text() and "ya29.fake" not in (tmp / "args").read_text()
    key = tmp / "check.p12"
    key.write_bytes(base64.b64decode(payload["keystore_b64"]))
    details = subprocess.run(
        ["keytool", "-list", "-v", "-storetype", "PKCS12", "-keystore", str(key), "-storepass:env", "P"],
        env={**os.environ, "P": password}, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert "Alias name: upload" in details and "4096-bit RSA key" in details
    fp = _fingerprint(key, password)
    printed = [line for line in r.stdout.splitlines() if "SHA-256" in line]
    assert printed == [f"Upload certificate SHA-256 (public): {fp}"]
    assert fp in (tmp / "summary").read_text()
    assert list((tmp / "rt").iterdir()) == []  # nothing left behind

    # A second run refuses: the secret holds a version.
    r = _run(_steps(KEYGEN, "keygen")[GENERATE]["run"], env, tmp)
    assert r.returncode == 1 and "already holds 1 version" in r.stdout
    assert not (tmp / "payload.2").exists()

    # The sign job reads that version and signs as before.
    subprocess.run(["zip", "-q", str(tmp / "registry-unsigned.aab"), "-j", str(tmp / "summary")], check=True)
    sign = _steps(ANDROID, "sign")["Sign with the upload key"]["run"]
    r = _run(sign, env, tmp)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "jar verified" in r.stdout
    assert (tmp / "registry-upload.aab.sha256").read_text().endswith("registry-upload.aab\n")
    assert (r.stdout + r.stderr).replace(f"::add-mask::{password}", "").count(password) == 0
    assert list((tmp / "rt").iterdir()) == []
    cert = subprocess.run(
        ["keytool", "-printcert", "-jarfile", str(tmp / "registry-upload.aab")],
        capture_output=True,
        text=True,
    ).stdout
    assert fp in cert


@needs_java
def test_keygen_refuses_a_disabled_version_and_reports_a_race(fake):
    tmp, env = fake
    (tmp / "versions").write_text("DISABLED\n")
    r = _run(_steps(KEYGEN, "keygen")[GENERATE]["run"], env, tmp)
    assert r.returncode == 1 and "Nothing was done" in r.stdout
    (tmp / "versions").write_text("DESTROYED\n")
    r = _run(_steps(KEYGEN, "keygen")[GENERATE]["run"], {**env, "FAKE_RACE": "1"}, tmp)
    assert r.returncode == 1 and "now holds 2 live versions" in r.stdout
    assert "SHA-256" not in r.stdout
    assert list((tmp / "rt").iterdir()) == []


# --- The main pipeline's guards ---------------------------------------------------------------------------------


def _guard():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("tf_plan_guard", ROOT / "scripts/tf_plan_guard.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("tf_plan_guard", mod)
    spec.loader.exec_module(mod)
    return mod


def _create(address: str, after: dict, unknown: dict | None = None) -> dict:
    return {
        "address": address,
        "type": address.split(".")[0],
        "name": address.split(".")[1].split("[")[0],
        "change": {"actions": ["create"], "before": None, "after": after, "after_unknown": unknown or {}},
    }


def _failing(*changes: dict) -> dict[str, list[str]]:
    """The main root's guards that read identities and grants (the others need a whole plan's variables)."""
    guard = _guard()
    variables = {"service": {"value": "registry-coffee"}, "project_id": {"value": "coffee-data-tracker"}}
    doc = {"format_version": "1.2", "resource_changes": list(changes), "variables": variables}
    plan = guard.load(json.dumps(doc))
    checks = {
        "no-delete-or-replace": guard.no_delete_or_replace,
        "workload-identity": guard.workload_identity,
        "guarded-accounts": guard.guarded_accounts,
    }
    return {n: bad for n, fn in checks.items() if (bad := fn(plan))}


def test_the_main_roots_play_changes_pass_its_guards():
    """As the plan of this PR shows them: the secret's id and the accounts' emails are unknown until applied."""
    secret = {"secret_id": "play-upload-keystore"}
    changes = [
        _create("google_secret_manager_secret.play_upload", secret, {"id": True}),
        _create(
            "google_service_account.play_keygen",
            {"account_id": "registry-coffee-play-keygen"},
            {"email": True},
        ),
        _create(
            "google_service_account.play_sign", {"account_id": "registry-coffee-play-sign"}, {"email": True}
        ),
        *[
            _create(
                f'google_secret_manager_secret_iam_member.play_keygen["{k}"]',
                {"role": r},
                {"secret_id": True, "member": True},
            )  # fmt: skip
            for k, r in (
                ("add_version", "roles/secretmanager.secretVersionAdder"),
                ("metadata", "roles/secretmanager.viewer"),
            )  # fmt: skip
        ],
        _create(
            "google_secret_manager_secret_iam_member.play_sign",
            {"role": "roles/secretmanager.secretAccessor"},
            {"secret_id": True, "member": True},
        ),  # fmt: skip
    ]
    assert _failing(*changes) == {}


def test_the_sign_ins_could_not_go_through_the_main_pipeline():
    """Why they are genesis's: the main guard refuses any pool, provider or workloadIdentityUser grant."""
    pool = _create(
        "google_iam_workload_identity_pool.play_sign", {"workload_identity_pool_id": "github-play-sign"}
    )
    grant = _create(
        "google_service_account_iam_member.play_sign_from_github",
        {"role": "roles/iam.workloadIdentityUser", "member": "principalSet://iam.googleapis.com/x",
         "service_account_id": "projects/p/serviceAccounts/registry-coffee-play-sign@p.iam.gserviceaccount.com"},
    )  # fmt: skip
    assert set(_failing(pool)) == {"workload-identity"}
    assert "workload-identity" in _failing(grant)
