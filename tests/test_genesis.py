"""The genesis root and the bootstrap's CI route (docs/app/RUNNING.md, "Changing the bootstrap" and "Genesis").

- The genesis plan is exactly src/terraform/genesis/expected-changes.txt: 15 imports and 26 creates, read here from
  the code, and `tf_plan_guard.py expect` refuses anything else.
- The boundary: the bootstrap apply account (tf_boot) holds nothing that changes an identity, a pool or provider,
  the state or plans buckets' IAM or billing; its project IAM condition names exactly the roles the bootstrap grants;
  the bootstrap root declares none of genesis's resources, and forgets exactly the ones genesis adopts.
- The bootstrap guards (`check --root bootstrap`) refuse a plan that crosses that line.
- bootstrap-genesis.yml refuses once genesis has run, and its owner token never reaches the log, a step summary or an
  output.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
GENESIS = ROOT / "src/terraform/genesis"
BOOTSTRAP = ROOT / "src/terraform/bootstrap"
WORKFLOWS = ROOT / ".github/workflows"
SCRIPT = ROOT / "scripts/tf_plan_guard.py"

_spec = importlib.util.spec_from_file_location("tf_plan_guard", SCRIPT)
assert _spec and _spec.loader
guard = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("tf_plan_guard", guard)
_spec.loader.exec_module(guard)

RESOURCE = re.compile(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', re.M | re.S)
FAKE_TOKEN = "ya29.FAKE-owner-token-0123456789abcdef"  # invented


def _code(path: Path) -> str:
    """HCL without comment lines or trailing comments (no '#' appears inside this repo's genesis strings)."""
    return "\n".join(line.split("#")[0].rstrip() for line in path.read_text().splitlines())


def _map_keys(code: str, name: str) -> list[str]:
    """The keys of a literal map assigned to `name` (a local or a for_each), in order."""
    m = re.search(rf"\b{name}\s*=\s*\{{(.*?)^\s*\}}", code, re.S | re.M)
    assert m, name
    return re.findall(r"^\s*(\w+)\s*=", m.group(1), re.M)


def _genesis_addresses() -> set[str]:
    locals_code = _code(GENESIS / "iam.tf")
    out = set()
    for tf in sorted(GENESIS.glob("*.tf")):
        for kind, name, body in RESOURCE.findall(_code(tf)):
            fe = re.search(r"^\s*for_each\s*=\s*(\S+)", body, re.M)
            if not fe:
                out.add(f"{kind}.{name}")
                continue
            if fe.group(1) == "{":
                keys = _map_keys(body, "for_each")
            else:
                assert fe.group(1).startswith("local."), fe.group(1)
                keys = _map_keys(locals_code, fe.group(1).removeprefix("local."))
            assert keys, (kind, name)
            out |= {f'{kind}.{name}["{k}"]' for k in keys}
    return out


def _expected() -> list[tuple[str, str]]:
    lines = [ln.strip() for ln in (GENESIS / "expected-changes.txt").read_text().splitlines()]
    return [tuple(ln.split(" ", 1)) for ln in lines if ln and not ln.startswith("#")]


def _imports() -> list[str]:
    return re.findall(r"^\s*to\s*=\s*(\S+)", _code(GENESIS / "imports.tf"), re.M)


# --- The expected change set --------------------------------------------------------------------------------------


def test_the_expected_change_set_is_the_code_15_imports_and_26_creates():
    expected = _expected()
    assert len(expected) == len(set(expected))
    imports = {a for act, a in expected if act == "import"}
    creates = {a for act, a in expected if act == "create"}
    assert {act for act, _ in expected} == {"import", "create"}  # no update, delete, forget or move, ever
    assert imports == set(_imports()) and len(imports) == 15
    assert creates == _genesis_addresses() - imports and len(creates) == 26
    assert imports <= _genesis_addresses()


def test_the_bootstrap_forgets_exactly_what_genesis_imports():
    removed = re.findall(r"^\s*from\s*=\s*(\S+)", _code(BOOTSTRAP / "moved_to_genesis.tf"), re.M)
    assert sorted(removed) == sorted(_imports()) == sorted(guard.BOOTSTRAP_FORGET_ALLOWED)
    assert _code(BOOTSTRAP / "moved_to_genesis.tf").count("destroy = false") == 15
    for address in removed:  # gone from the bootstrap's code
        kind, name = address.split(".")
        assert not any(
            (k, n) == (kind, name) for tf in BOOTSTRAP.glob("*.tf") for k, n, _ in RESOURCE.findall(_code(tf))
        )


def test_both_roots_need_a_terraform_that_forgets_without_reading():
    for root in (GENESIS, BOOTSTRAP):
        assert 'required_version = "~> 1.9, >= 1.9.3"' in (root / "versions.tf").read_text(), root
    for wf in ("bootstrap-plan.yml", "bootstrap-apply.yml", "bootstrap-genesis.yml"):
        assert 'terraform_version: "1.9.8"' in (WORKFLOWS / wf).read_text()


# --- The boundary -------------------------------------------------------------------------------------------------


IDENTITY_TYPES = {
    "google_iam_workload_identity_pool",
    "google_iam_workload_identity_pool_provider",
    "google_service_account",
    "google_service_account_key",
    "google_storage_bucket",
    "google_billing_account_iam_member",
}


def test_the_bootstrap_declares_no_identity_bucket_or_billing_grant():
    kinds = {k for tf in BOOTSTRAP.glob("*.tf") for k, _, _ in RESOURCE.findall(_code(tf))}
    assert not kinds & IDENTITY_TYPES
    assert kinds <= guard.BOOTSTRAP_TYPES
    assert not list(BOOTSTRAP.glob("main.tf")) and not list(BOOTSTRAP.glob("outputs.tf"))


def _tf_boot_grants() -> list[tuple[str, str, str]]:
    """(type, name, body) of every genesis grant to the bootstrap apply account."""
    return [
        (k, n, b)
        for tf in GENESIS.glob("*.tf")
        for k, n, b in RESOURCE.findall(_code(tf))
        if re.search(r"member\s*=\s*local\.boot_member\b", b)
    ]


def test_the_bootstrap_apply_account_holds_only_these_grants():
    grants = {f"{k}.{n}" for k, n, _ in _tf_boot_grants()}
    assert grants == {
        "google_storage_bucket_iam_member.tf_boot_state",
        "google_storage_bucket_iam_member.tf_boot_plans",
        "google_project_iam_member.tf_boot",
        "google_project_iam_member.tf_boot_project_iam",
        "google_artifact_registry_repository_iam_member.tf_boot",
        "google_storage_bucket_iam_member.tf_boot",
        "google_service_account_iam_member.tf_boot",
    }
    iam = _code(GENESIS / "iam.tf")
    project = re.search(r'resource "google_project_iam_member" "tf_boot" \{(.*?)^\}', iam, re.S | re.M).group(
        1
    )
    assert sorted(re.findall(r'"(roles/[^"]+)"', project)) == [
        "roles/browser",
        "roles/iam.roleAdmin",
        "roles/iam.securityReviewer",
    ]
    # Its resource IAM is on the five runtime accounts and three data buckets: never the state or plans bucket, a
    # pipeline account, or a project-wide grant.
    assert _map_keys(iam, "granted_buckets") == ["staging", "admin_state", "admin_snapshots"]
    buckets = re.search(r"granted_buckets\s*=\s*\{(.*?)\}", iam, re.S).group(1)
    assert "tfstate" not in buckets and "tf-plans" not in buckets
    accounts = re.search(r"runtime_accounts\s*=\s*\{(.*?)\} :", iam, re.S).group(1)
    assert sorted(re.findall(r'-(run|ingest|ingest-sched|usage|admin-run)"', accounts)) == sorted(
        ["run", "ingest", "ingest-sched", "usage", "admin-run"]
    )
    assert "tf-" not in accounts and "deploy" not in accounts
    # The state and plans access is conditioned to the bootstrap's own prefixes.
    for name in ("tf_boot_state", "tf_boot_plans", "tf_boot_plan_state", "tf_boot_plan_plans"):
        body = re.search(
            rf'resource "google_storage_bucket_iam_member" "{name}" \{{(.*?)^\}}', iam, re.S | re.M
        )
        assert body and "condition {" in body.group(1) and "boot_" in body.group(1), name


FORBIDDEN_PERMISSIONS = re.compile(
    r"^(iam\.workloadIdentityPool|iam\.serviceAccounts\.(create|delete|getAccessToken|actAs|signBlob|signJwt)$|"
    r"iam\.serviceAccountKeys\.|billing\.|resourcemanager\.projects\.setIamPolicy$|storage\.objects\.)"
)


def test_no_custom_role_of_the_bootstrap_apply_account_touches_an_identity():
    iam = _code(GENESIS / "iam.tf")
    role = re.search(
        r'resource "google_project_iam_custom_role" "tf_boot_resource_iam" \{(.*?)^\}', iam, re.S | re.M
    )
    perms = re.findall(r'"([a-z]+\.[A-Za-z.]+)"', role.group(1).split("permissions", 1)[1])
    assert perms and all(p.endswith(("getIamPolicy", "setIamPolicy")) for p in perms)
    assert not [p for p in perms if FORBIDDEN_PERMISSIONS.match(p)]


def _bootstrap_project_roles() -> set[str]:
    """Every role the bootstrap grants on the project: predefined roles by name, custom roles by id."""
    code = _code(BOOTSTRAP / "iam.tf")
    role_ids = dict(
        re.findall(r'resource "google_project_iam_custom_role" "(\w+)" \{[^}]*?role_id\s*=\s*"(\w+)"', code)
    )
    roles = set()
    for kind, _, body in RESOURCE.findall(code):
        if kind != "google_project_iam_member":
            continue
        roles |= set(re.findall(r'"(roles/[^"]+)"', body))
        roles |= {
            f"projects/coffee-data-tracker/roles/{role_ids[r]}"
            for r in re.findall(r"custom_role\.(\w+)\.id", body)
        }
    return roles


def test_the_project_iam_condition_is_exactly_the_roles_the_bootstrap_grants():
    iam = _code(GENESIS / "iam.tf")
    block = re.search(r"bootstrap_project_roles = concat\((.*?)^  \)", iam, re.S | re.M).group(1)
    predefined = set(re.findall(r'"(roles/[^"]+)"', block))
    custom = {f"projects/coffee-data-tracker/roles/{r}" for r in re.findall(r'"(tf\w+)"', block)}
    assert predefined | custom == _bootstrap_project_roles()
    # And none of them is the account's own: it can't widen itself.
    assert (
        not {"roles/iam.roleAdmin", "roles/resourcemanager.projectIamAdmin", "roles/iam.securityAdmin"}
        & predefined
    )
    assert "modifiedGrantsByRole" in iam and ".hasOnly([" in iam


def test_the_bootstrap_identities_sign_in_only_from_their_own_workflows():
    main = _code(GENESIS / "main.tf")
    assert 'boot_workflow  = "${local.workflows}/bootstrap-apply.yml@refs/heads/main"' in main
    assert "\"assertion.environment == '${var.bootstrap_environment}'\"" in main
    assert re.search(r'for f in \["terraform-plan\.yml", "bootstrap-plan\.yml"\]', main)
    assert "bootstrap_environment" in (GENESIS / "variables.tf").read_text()
    assert re.search(
        r'variable "bootstrap_environment" \{[^}]*default\s*=\s*"bootstrap-apply"',
        (GENESIS / "variables.tf").read_text(),
    )
    for wf in ("bootstrap-plan.yml", "bootstrap-apply.yml"):
        assert (WORKFLOWS / wf).exists()


# --- The bootstrap guards -----------------------------------------------------------------------------------------


def _plan(*changes: dict) -> dict:
    return {"format_version": "1.2", "variables": {}, "resource_changes": list(changes)}


def _rc(address: str, actions: list[str], after: dict | None = None, **extra) -> dict:
    rtype = address.split(".")[0]
    rc = {
        "address": address,
        "type": rtype,
        "name": address.split(".")[1].split("[")[0],
        "change": {"actions": actions, "before": None, "after": after, "after_unknown": {}},
    }
    rc.update(extra)
    return rc


def _failing(d: dict) -> dict[str, list[str]]:
    return {n: bad for n, _, bad in guard.run_guards(guard.load(json.dumps(d)), "bootstrap") if bad}


APPLY = "serviceAccount:registry-coffee-tf-apply@coffee-data-tracker.iam.gserviceaccount.com"
PLAN = "serviceAccount:registry-coffee-tf-plan@coffee-data-tracker.iam.gserviceaccount.com"
SA = "projects/coffee-data-tracker/serviceAccounts/{}@coffee-data-tracker.iam.gserviceaccount.com"


def test_the_first_bootstrap_run_after_genesis_passes():
    d = _plan(
        *[_rc(a, ["forget"]) for a in sorted(guard.BOOTSTRAP_FORGET_ALLOWED)],
        _rc('google_project_iam_member.tf_plan["roles/browser"]', ["create"],
            {"project": "coffee-data-tracker", "role": "roles/browser", "member": PLAN}),
        _rc('google_project_iam_member.admin_sql["client"]', ["create"],
            {"role": "roles/cloudsql.client", "member": APPLY.replace("tf-apply", "admin-run")}),
        _rc('google_service_account_iam_member.tf_apply_acts_as["admin"]', ["create"],
            {"service_account_id": SA.format("registry-coffee-admin-run"), "role": "roles/iam.serviceAccountUser",
             "member": APPLY}),
        _rc("google_project_iam_custom_role.tf_cloud_sql", ["update"],
            {"role_id": "tfApplyCloudSql", "permissions": ["cloudsql.instances.get"]}),
    )  # fmt: skip
    assert _failing(d) == {}
    out = guard.render(guard.load(json.dumps(d)), "bootstrap")
    assert 'google_project_iam_member.tf_plan["roles/browser"]' in out and "FAIL" not in out


@pytest.mark.parametrize(
    ("change", "guards"),
    [
        (_rc("google_iam_workload_identity_pool.tf_plan", ["forget"], previous_address="google_iam_workload_identity_pool.x"),
         {"no-delete-or-replace", "genesis-boundary"}),
        (_rc("google_project_iam_member.tf_plan_custom", ["forget"]), {"no-delete-or-replace"}),
        (_rc("google_project_iam_member.tf_plan_budget", ["delete"]), {"no-delete-or-replace"}),
        (_rc("google_iam_workload_identity_pool_provider.extra", ["create"], {"attribute_condition": "true"}),
         {"genesis-boundary", "bootstrap-grants"}),
        (_rc("google_service_account.extra", ["create"], {"account_id": "x-extra"}), {"genesis-boundary", "bootstrap-grants"}),
        (_rc("google_storage_bucket_iam_member.x", ["create"],
             {"bucket": "coffee-data-tracker-tf-plans", "role": "roles/storage.objectViewer", "member": APPLY}),
         {"genesis-boundary"}),
        (_rc("google_storage_bucket_iam_member.y", ["create"],
             {"bucket": "coffee-data-tracker-tfstate", "role": "roles/storage.objectViewer", "member": PLAN}),
         {"genesis-boundary"}),
        (_rc("google_project_iam_member.self", ["create"], {"role": "roles/run.viewer",
             "member": "serviceAccount:registry-coffee-tf-boot@coffee-data-tracker.iam.gserviceaccount.com"}),
         {"genesis-boundary", "bootstrap-grants"}),
        (_rc("google_service_account_iam_member.z", ["create"], {"service_account_id": SA.format("registry-coffee-tf-apply"),
             "role": "roles/iam.serviceAccountUser", "member": APPLY}),
         {"genesis-boundary", "bootstrap-grants"}),
        (_rc("google_project_iam_member.owner", ["create"], {"role": "roles/owner", "member": APPLY}), {"bootstrap-grants"}),
        (_rc("google_project_iam_member.other", ["create"], {"role": "roles/run.viewer", "member": "user:someone@example.com"}),
         {"bootstrap-grants"}),
        (_rc("google_project_iam_custom_role.wide", ["update"],
             {"role_id": "tfApplySecrets", "permissions": ["resourcemanager.projects.setIamPolicy"]}),
         {"bootstrap-grants"}),
        (_rc("google_project_iam_custom_role.genesis", ["update"],
             {"role_id": "tfBootstrapResourceIam", "permissions": ["storage.buckets.get"]}),
         {"genesis-boundary"}),
        (_rc("google_project_iam_binding.authoritative", ["create"], {"role": "roles/run.viewer", "members": [PLAN]}),
         {"genesis-boundary", "bootstrap-grants"}),
    ],
)  # fmt: skip
def test_the_bootstrap_guards_refuse_what_crosses_the_line(change, guards):
    assert set(_failing(_plan(change))) == guards


def test_an_unknown_member_or_role_fails_closed():
    rc = _rc("google_project_iam_member.u", ["create"], {"role": "roles/run.viewer", "member": None})
    rc["change"]["after_unknown"] = {"member": True}
    assert "bootstrap-grants" in _failing(_plan(rc))
    rc = _rc("google_project_iam_member.r", ["create"], {"role": None, "member": PLAN})
    rc["change"]["after_unknown"] = {"role": True}
    assert "bootstrap-grants" in _failing(_plan(rc))  # no custom role is created in the same plan


def test_the_main_guard_still_refuses_role_keys_in_its_root():
    d = _plan(_rc('google_project_iam_member.x["roles/browser"]', ["update"], {"role": "roles/browser"}))
    with pytest.raises(guard.Unreadable):
        guard.render(guard.load(json.dumps(d)))


# --- expect: the genesis plan, exactly ----------------------------------------------------------------------------


def _genesis_plan() -> list[dict]:
    out = []
    for act, address in _expected():
        rc = _rc(address, ["no-op"] if act == "import" else ["create"], {})
        if act == "import":
            rc["change"]["importing"] = {"id": "x"}
        out.append(rc)
    return out


def _expect(changes: list[dict], tmp_path: Path) -> subprocess.CompletedProcess:
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(_plan(*changes)))
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "expect", str(GENESIS / "expected-changes.txt"), str(p)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", "")},
    )


def test_expect_passes_the_exact_genesis_plan(tmp_path):
    r = _expect(_genesis_plan(), tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout == "PASS expected-changes: exactly the 41 expected changes\n"


def _with_data_read(changes):
    return changes + [_rc("data.google_project.this", ["read"], {})]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c + [_rc("google_project_iam_member.extra", ["create"], {})],  # one more
        lambda c: c[1:],  # one missing
        lambda c: (
            [dict(c[0], change=dict(c[0]["change"], actions=["update"]))] + c[1:]
        ),  # an import that changes
        lambda c: (
            c[:-1] + [dict(c[-1], change=dict(c[-1]["change"], actions=["delete", "create"]))]
        ),  # a replace
        lambda c: c + [_rc("google_storage_bucket.tf_state", ["delete"])],  # a delete
        lambda c: c + [_rc("google_storage_bucket.other", ["forget"])],  # a forget
        lambda c: c[:-1] + [dict(c[-1], previous_address="google_service_account_iam_member.old")],  # a move
    ],
)
def test_expect_refuses_anything_else(mutate, tmp_path):
    r = _expect(mutate(_genesis_plan()), tmp_path)
    assert r.returncode == 1 and r.stdout.startswith("FAIL expected-changes"), r.stdout


def test_expect_ignores_a_data_read(tmp_path):
    assert _expect(_with_data_read(_genesis_plan()), tmp_path).returncode == 0


def test_expect_without_its_file_refuses(tmp_path):
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(_plan()))
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "expect", str(tmp_path / "none.txt"), str(p)],
                       capture_output=True, text=True)  # fmt: skip
    assert r.returncode == 2


# --- bootstrap-genesis.yml ------------------------------------------------------------------------------------------


def _wf(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _steps(wf: dict, job: str) -> dict[str, dict]:
    return {s.get("name", s.get("uses", "")): s for s in wf["jobs"][job]["steps"]}


def test_genesis_runs_only_by_hand_from_main_in_its_environment():
    wf = _wf("bootstrap-genesis.yml")
    assert wf[True] == {"workflow_dispatch": None}  # PyYAML reads `on` as True
    assert wf["permissions"] == {}
    assert set(wf["jobs"]) == {"plan", "apply"}
    for job in wf["jobs"].values():
        assert job["environment"] == "bootstrap-genesis"
        assert "id-token" not in job["permissions"]
    assert "refs/heads/main" in wf["jobs"]["plan"]["if"]
    assert wf["jobs"]["apply"]["env"]["NEED_APPROVALS"] == "2"


def test_the_token_is_only_in_the_env_of_the_steps_that_call_google():
    text = (WORKFLOWS / "bootstrap-genesis.yml").read_text()
    wf = _wf("bootstrap-genesis.yml")
    users = 0
    for job in wf["jobs"].values():
        assert "GENESIS_ACCESS_TOKEN" not in json.dumps(job.get("env", {}))
        for step in job["steps"]:
            env = step.get("env", {})
            holds = [k for k, v in env.items() if "GENESIS_ACCESS_TOKEN" in str(v)]
            if not holds:
                continue
            users += 1
            assert holds == ["GOOGLE_OAUTH_ACCESS_TOKEN"], step.get("name")
            assert "with" not in step
    assert users == 7
    assert text.count("secrets.GENESIS_ACCESS_TOKEN") == users


@pytest.mark.parametrize("job", ["plan", "apply"])
def test_no_line_echoes_the_token_or_writes_it_to_a_summary_or_output(job):
    for step in _wf("bootstrap-genesis.yml")["jobs"][job]["steps"]:
        for line in step.get("run", "").splitlines():
            if "GOOGLE_OAUTH_ACCESS_TOKEN" not in line:
                continue
            assert "GITHUB_STEP_SUMMARY" not in line and "GITHUB_OUTPUT" not in line, line
            assert not re.search(r"\b(echo|tee|cat)\b", line) or line.strip().startswith("[ -n"), line
            assert re.match(
                r'^\s*(\[ -n "\$GOOGLE_OAUTH_ACCESS_TOKEN" \]|printf .*"\$GOOGLE_OAUTH_ACCESS_TOKEN" > )',
                line,
            ), line
            if "printf" in line:
                assert "-H @" not in line and "curl" not in line


def _run(script: str, tmp_path: Path, env: dict, curl_code: str = "404") -> subprocess.CompletedProcess:
    """Run a workflow step's script under GitHub's bash flags, with gh and curl replaced by stubs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "gh").write_text("#!/bin/sh\necho gh-called >&2\nexit 1\n")
    (bin_dir / "curl").write_text(
        f'#!/bin/sh\nfor a in "$@"; do echo "$a" >> {tmp_path}/curl.args; done\nprintf {curl_code}\n'
    )
    for f in ("gh", "curl"):
        (bin_dir / f).chmod(0o755)
    work = tmp_path / "work"
    (work / "src/terraform/genesis").mkdir(parents=True, exist_ok=True)
    runner_temp = tmp_path / "rt"
    runner_temp.mkdir(exist_ok=True)
    base = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "1",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        **{k: str(v) for k, v in _wf("bootstrap-genesis.yml")["env"].items()},
    }
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=work,
        env={**base, **env},
        capture_output=True,
        text=True,
    )


def test_genesis_refuses_once_the_marker_exists(tmp_path):
    gate = _steps(_wf("bootstrap-genesis.yml"), "plan")[
        "First attempt, started by the owner, approved by the second account, not yet applied"
    ]["run"]
    (tmp_path / "work/src/terraform/genesis").mkdir(parents=True)
    (tmp_path / "work/src/terraform/genesis/APPLIED").write_text("https://example.invalid/run\n")
    r = _run(gate, tmp_path, {"ACTOR": "owner"})
    assert r.returncode == 1 and "Genesis has run" in r.stdout
    assert "gh-called" not in r.stderr  # refused before asking GitHub anything
    assert _run(gate, tmp_path, {"ACTOR": "jtouleyrou"}).returncode == 1


@pytest.mark.parametrize(("code", "rc", "said"), [("404", 0, "genesis can run"), ("200", 1, "genesis has run"),
                                                  ("403", 1, "Couldn't tell"), ("500", 1, "Couldn't tell")])  # fmt: skip
def test_genesis_refuses_once_the_bootstrap_apply_account_exists(tmp_path, code, rc, said):
    absent = _steps(_wf("bootstrap-genesis.yml"), "plan")["The bootstrap apply account doesn't exist yet"][
        "run"
    ]
    r = _run(absent, tmp_path, {"GOOGLE_OAUTH_ACCESS_TOKEN": FAKE_TOKEN}, curl_code=code)
    assert r.returncode == rc and said in r.stdout, r.stdout + r.stderr
    args = (tmp_path / "curl.args").read_text()
    assert FAKE_TOKEN not in args  # curl reads it from a header file, never its arguments
    assert FAKE_TOKEN not in r.stdout + r.stderr
    assert not list((tmp_path / "rt").glob("*.hdr"))  # the header file is gone


def test_the_revoke_step_never_prints_the_token(tmp_path):
    revoke = _steps(_wf("bootstrap-genesis.yml"), "apply")["Revoke the token"]["run"]
    r = _run(revoke, tmp_path, {"GOOGLE_OAUTH_ACCESS_TOKEN": FAKE_TOKEN}, curl_code="200")
    assert r.returncode == 0 and "answered 200" in r.stdout
    assert FAKE_TOKEN not in r.stdout + r.stderr + (tmp_path / "curl.args").read_text()
    assert not list((tmp_path / "rt").glob("*.form"))
    assert not (tmp_path / "summary").exists() and not (tmp_path / "output").exists()


def test_terraform_errors_never_show_the_token():
    log = f'Error: oauth2: token {FAKE_TOKEN} rejected\n  with google_service_account.x["{FAKE_TOKEN}"],\n  on main.tf line 3\n'
    out = guard.errors_text("plan", log, {"GOOGLE_OAUTH_ACCESS_TOKEN": FAKE_TOKEN})
    assert FAKE_TOKEN not in out and guard.normalize(FAKE_TOKEN) not in guard.normalize(out)


# --- bootstrap-plan.yml and bootstrap-apply.yml ---------------------------------------------------------------------


def test_the_bootstrap_workflows_wait_for_genesis_and_use_their_own_accounts():
    for name in ("bootstrap-plan.yml", "bootstrap-apply.yml"):
        text = (WORKFLOWS / name).read_text()
        assert "src/terraform/genesis/APPLIED" in text
        assert "registry-coffee-tf-boot-plan@" in text
        assert "-refresh=false" in text  # the plan account reads only its state
        assert "--root bootstrap" in text
    apply = _wf("bootstrap-apply.yml")
    assert apply["jobs"]["apply"]["environment"] == "bootstrap-apply"
    assert (
        "apply_provider=$pool/github-tf-boot/providers/github"
        in (WORKFLOWS / "bootstrap-apply.yml").read_text()
    )
    assert apply[True]["push"]["paths"][0] == "src/terraform/bootstrap/**"
    plan = _wf("bootstrap-plan.yml")
    assert (
        "pull_request" in plan[True]
        and "<!-- bootstrap-plan -->" in (WORKFLOWS / "bootstrap-plan.yml").read_text()
    )


def test_the_main_apply_ignores_the_other_roots():
    paths = _wf("terraform-apply.yml")[True]["push"]["paths"]
    assert "!src/terraform/bootstrap/**" in paths and "!src/terraform/genesis/**" in paths


def test_no_owner_shell_script_applies_terraform():
    assert not (ROOT / "scripts/tf_break_glass.sh").exists()
    assert not (ROOT / "docs/ingestion/final-shell-run.sh").exists()
    for sh in [*ROOT.glob("scripts/*.sh"), *ROOT.glob("docs/**/*.sh")]:
        assert not re.search(r"\bterraform\b[^\n]*\bapply\b", sh.read_text()), sh
