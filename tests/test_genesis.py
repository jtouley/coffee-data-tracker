"""The genesis root and the bootstrap's CI route (docs/app/RUNNING.md, "Changing the bootstrap" and "Genesis").

- The genesis plan lies within src/terraform/genesis/expected-changes.txt: 27 imports (17 unchanged, 9 custom roles
  updated in place, 1 grant replaced) and 36 creates (6 of them the Play upload key's sign-ins, 4 the
  admin secrets' account and its sign-in, 1 the deploy account acting as the admin's), read here from the code;
  `tf_plan_guard.py expect` refuses anything else, and lets a run after a partial apply finish the rest.
- The boundary: the bootstrap apply account (tf_boot) holds nothing that creates or edits a role, changes an identity,
  a pool or provider, any service account's IAM, the state or plans buckets' IAM or billing; its project IAM
  conditions name exactly the roles the bootstrap grants, at most 10 per condition; the bootstrap root declares no
  custom role and none of genesis's resources, and forgets exactly the ones genesis adopts.
- The bootstrap guards (`check --root bootstrap`) refuse a plan that crosses that line (the review's reproductions).
- bootstrap-genesis.yml refuses once genesis has run or a target is missing, its owner token never reaches the log, a
  step summary or an output, and it is revoked.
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
            elif fe.group(1).startswith("toset(["):
                keys = re.findall(r'"([^"]+)"', body[body.index("toset([") : body.index("])")])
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


def _base(address: str) -> str:
    return address.split("[")[0]


def test_the_expected_change_set_is_the_code_27_imports_and_36_creates():
    expected = _expected()
    assert len({a for _, a in expected}) == len(expected)
    by_action: dict[str, set[str]] = {}
    for act, a in expected:
        by_action.setdefault(act, set()).add(a)
    # no delete, forget or move, ever; one replace, of a grant gaining a condition
    assert set(by_action) == {"import", "import~update", "import~record", "import+create+delete", "create"}
    # the two whose import Terraform calls an update, as the first real plan showed; each other import is a no-op
    assert by_action["import~record"] == {
        "google_storage_bucket.tf_plans",
        "google_billing_account_iam_member.tf_apply",
    }
    imports = (
        by_action["import"]
        | by_action["import~record"]
        | by_action["import~update"]
        | by_action["import+create+delete"]
    )
    assert imports == set(_imports()) and len(imports) == 27
    assert len(by_action["import"] | by_action["import~record"]) == 17  # nothing real changes
    # only custom roles may change on import: genesis's definition replaces what the bootstrap set
    assert {_base(a).split(".")[0] for a in by_action["import~update"]} == {"google_project_iam_custom_role"}
    assert len(by_action["import~update"]) == 9
    assert by_action["import+create+delete"] == {"google_storage_bucket_iam_member.tf_plan_plans"}
    creates = by_action["create"]
    assert creates == _genesis_addresses() - imports and len(creates) == 36
    assert imports <= _genesis_addresses()


def test_the_bootstrap_forgets_exactly_what_genesis_imports():
    removed = re.findall(r"^\s*from\s*=\s*(\S+)", _code(BOOTSTRAP / "moved_to_genesis.tf"), re.M)
    assert sorted(removed) == sorted({_base(a) for a in _imports()}) == sorted(guard.BOOTSTRAP_FORGET_ALLOWED)
    assert _code(BOOTSTRAP / "moved_to_genesis.tf").count("destroy = false") == len(removed) == 24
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
    # every custom role, and all IAM on service accounts, is genesis's
    assert not kinds & {"google_project_iam_custom_role", "google_service_account_iam_member"}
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
    }
    iam = _code(GENESIS / "iam.tf")
    project = re.search(r'resource "google_project_iam_member" "tf_boot" \{(.*?)^\}', iam, re.S | re.M).group(
        1
    )
    assert sorted(re.findall(r'"(roles/[^"]+)"', project)) == ["roles/browser", "roles/iam.securityReviewer"]
    # Its resource IAM is on the image repository and three data buckets: never the state or plans bucket, a service
    # account, or a project-wide grant. The apply account's actAs on the five runtime accounts is genesis's own.
    assert _map_keys(iam, "granted_buckets") == ["staging", "admin_state", "admin_snapshots"]
    buckets = re.search(r"granted_buckets\s*=\s*\{(.*?)\}", iam, re.S).group(1)
    assert "tfstate" not in buckets and "tf-plans" not in buckets
    accounts = re.search(r"runtime_accounts\s*=\s*\{(.*?)\} :", iam, re.S).group(1)
    assert sorted(re.findall(r'-(run|ingest|ingest-sched|usage|admin-run)"', accounts)) == sorted(
        ["run", "ingest", "ingest-sched", "usage", "admin-run"]
    )
    assert "tf-" not in accounts and "deploy" not in accounts
    acts_as = re.search(
        r'resource "google_service_account_iam_member" "tf_apply_acts_as" \{(.*?)^\}', iam, re.S | re.M
    ).group(1)
    assert "local.apply_member" in acts_as and "local.runtime_accounts[each.value]" in acts_as
    # The state and plans access is conditioned to the bootstrap's own prefixes.
    for name in ("tf_boot_state", "tf_boot_plans", "tf_boot_plan_state", "tf_boot_plan_plans"):
        body = re.search(
            rf'resource "google_storage_bucket_iam_member" "{name}" \{{(.*?)^\}}', iam, re.S | re.M
        )
        assert body and "condition {" in body.group(1) and "boot_" in body.group(1), name


FORBIDDEN_PERMISSIONS = re.compile(
    r"^(iam\.workloadIdentityPool|iam\.serviceAccounts\.|iam\.serviceAccountKeys\.|iam\.roles\.|billing\.|"
    r"resourcemanager\.projects\.setIamPolicy$|storage\.objects\.)"
)


def _custom_role_permissions(name: str) -> list[str]:
    iam = _code(GENESIS / "iam.tf")
    role = re.search(rf'resource "google_project_iam_custom_role" "{name}" \{{(.*?)^\}}', iam, re.S | re.M)
    assert role, name
    return re.findall(r'"([a-z]+\.[A-Za-z.]+)"', role.group(1).split("permissions", 1)[1])


def test_no_custom_role_of_the_bootstrap_apply_account_touches_an_identity():
    perms = _custom_role_permissions("tf_boot_resource_iam")
    assert perms and all(p.endswith(("get", "getIamPolicy", "setIamPolicy")) for p in perms)
    assert not [p for p in perms if FORBIDDEN_PERMISSIONS.match(p)]
    assert sorted(p.split(".")[0] for p in perms) == ["artifactregistry"] * 2 + ["storage"] * 2


# Predefined roles that hold an iam.roles.* permission that creates, edits, deletes or undeletes a role
# (https://cloud.google.com/iam/docs/roles-permissions/iam), and the basic roles.
ROLE_EDITORS = {
    "roles/owner",
    "roles/editor",
    "roles/iam.roleAdmin",
    "roles/iam.organizationRoleAdmin",
    "roles/iam.securityAdmin",
}


def test_the_bootstrap_apply_account_can_neither_create_nor_edit_a_role():
    """The review's owner-escalation path: tf_boot holding roleAdmin could widen a role it may grant (or genesis's own)
    to anything, then grant it. So no role and no permission of tf_boot's may touch iam.roles.*."""
    iam = _code(GENESIS / "iam.tf")
    held = set()
    for _, _, body in _tf_boot_grants():
        held |= set(re.findall(r'"(roles/[^"]+)"', body))
    # projectIamAdmin (resourcemanager.projects.get/getIamPolicy/setIamPolicy, conditioned) and storage.objectAdmin (on
    # its own state and plans prefixes) hold no iam.roles.* permission either.
    assert held == {
        "roles/browser",
        "roles/iam.securityReviewer",
        "roles/resourcemanager.projectIamAdmin",
        "roles/storage.objectAdmin",
    }
    assert not held & ROLE_EDITORS
    assert not [p for p in _custom_role_permissions("tf_boot_resource_iam") if p.startswith("iam.roles.")]
    # what it may grant can't edit a role either: no listed role is a role editor, and no custom role it may grant
    # holds an iam.roles.* permission
    granted = set(re.findall(r'"(roles/[^"]+)"', re.search(r"bootstrap_project_roles = \{(.*?)^  \}", iam,
                                                              re.S | re.M).group(1)))  # fmt: skip
    assert not granted & ROLE_EDITORS
    for name, _ in re.findall(r'resource "google_project_iam_custom_role" "(\w+)" \{()', iam):
        assert not [p for p in _custom_role_permissions(name) if p.startswith("iam.roles.")], name


def _bootstrap_project_roles() -> set[str]:
    """Every role the bootstrap grants on the project: predefined roles by name, genesis's custom roles by id."""
    code = _code(BOOTSTRAP / "iam.tf")
    roles = set()
    for kind, _, body in RESOURCE.findall(code):
        if kind != "google_project_iam_member":
            continue
        roles |= set(re.findall(r'"(roles/[^"]+)"', body))
        roles |= {f"projects/coffee-data-tracker/roles/{r}" for r in re.findall(r'roles/(tf\w+)"', body)}
    return roles


def _condition_lists() -> dict[str, list[str]]:
    """tf_boot's project IAM conditions: each binding's hasOnly() list, as Terraform renders it."""
    iam = _code(GENESIS / "iam.tf")
    block = re.search(r"bootstrap_project_roles = \{(.*?)^  \}", iam, re.S | re.M).group(1)
    out = {}
    for key, body in re.findall(r"^    (\w+) = \[(.*?)\]", block, re.S | re.M):
        out[key] = [
            r.replace("${var.project_id}", "coffee-data-tracker") for r in re.findall(r'"([^"]+)"', body)
        ]
    return out


def test_the_project_iam_conditions_are_exactly_the_roles_the_bootstrap_grants():
    lists = _condition_lists()
    assert set(lists) == {"reads", "writes", "custom"}
    every = [r for roles in lists.values() for r in roles]
    assert len(every) == len(set(every))
    assert set(every) == _bootstrap_project_roles()
    # And none of them is the account's own: it can't widen itself.
    assert not ({"roles/resourcemanager.projectIamAdmin"} | ROLE_EDITORS) & set(every)
    iam = _code(GENESIS / "iam.tf")
    binding = re.search(
        r'resource "google_project_iam_member" "tf_boot_project_iam" \{(.*?)^\}', iam, re.S | re.M
    )
    body = binding.group(1)
    assert "for_each = local.bootstrap_project_roles" in body
    assert 'role     = "roles/resourcemanager.projectIamAdmin"' in body
    # one hasOnly() per condition, over that binding's list alone
    assert body.count(".hasOnly(") == 1 and "for r in each.value" in body


def test_no_condition_lists_more_than_10_roles():
    """Google: at most 10 role names in one modifiedGrantsByRole hasOnly() list, string constants only
    (https://cloud.google.com/iam/docs/setting-limits-on-granting-roles). A longer list fails at apply."""
    for key, roles in _condition_lists().items():
        assert 1 <= len(roles) <= 10, (key, len(roles))
    too_many = {"x": [f"roles/r{i}" for i in range(11)]}
    assert [k for k, v in too_many.items() if len(v) > 10] == ["x"]  # the check itself bites


def test_the_bootstrap_identities_sign_in_only_from_their_own_workflows():
    main = _code(GENESIS / "main.tf")
    assert 'boot_workflow  = "${local.workflows}/bootstrap-apply.yml@refs/heads/main"' in main
    assert "\"assertion.environment == '${var.bootstrap_environment}'\"" in main
    assert re.search(r'for f in \["terraform-plan\.yml", "bootstrap-plan\.yml"\]', main)
    assert "bootstrap_environment" in (GENESIS / "variables.tf").read_text()
    assert re.search(
        r'variable "bootstrap_environment" \{[^}]*default\s*=\s*"terraform-apply"',
        (GENESIS / "variables.tf").read_text(),
    )
    for wf in ("bootstrap-plan.yml", "bootstrap-apply.yml"):
        assert (WORKFLOWS / wf).exists()
    # The two applies and the admin's secrets share one environment, so each sign-in must pin its own workflow file:
    # the claims are in a local, and the provider's own condition must use it.
    for role, workflow in (("apply", "terraform-apply.yml"), ("boot", "bootstrap-apply.yml")):
        assert re.search(
            rf'{role}_workflow\s*= "\$\{{local\.workflows\}}/{re.escape(workflow)}@refs/heads/main"', main
        )
        pin = re.search(rf"^\s*{role}_file\s*=\s*(.+)$", main, re.M).group(1)
        for claim in ("workflow_ref", "job_workflow_ref"):
            assert f"assertion.{claim} == '${{local.{role}_workflow}}'" in pin, (role, claim)
        provider = main.split(f'resource "google_iam_workload_identity_pool_provider" "tf_{role}" {{', 1)[1]
        condition = re.search(r'attribute_condition = join\(" && ", \[(.*?)\]\)', provider, re.S).group(1)
        assert f"local.{role}_file," in condition and "local.on_main," in condition, role


# --- The bootstrap guards -----------------------------------------------------------------------------------------


def _plan(*changes: dict) -> dict:
    return {"format_version": "1.2", "variables": {"project_id": {"value": "coffee-data-tracker"}},
            "resource_changes": list(changes)}  # fmt: skip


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
        _rc('google_project_iam_member.tf_apply_custom["cloud_sql"]', ["create"],
            {"role": "projects/coffee-data-tracker/roles/tfApplyCloudSql", "member": APPLY}),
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
         {"genesis-boundary", "bootstrap-grants"}),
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
    assert "bootstrap-grants" in _failing(_plan(rc))


# The review's reproductions (a crafted plan that passed all three guards before this change).
PROBE_FOREIGN = _rc("google_project_iam_member.x", ["create"], {
    "project": "coffee-data-tracker", "role": "roles/run.admin", "condition": [],
    "member": "serviceAccount:registry-coffee-tf-apply@attacker-proj1.iam.gserviceaccount.com"})  # fmt: skip
PROBE_WIDEN = _rc("google_project_iam_custom_role.tf_log_exclusions", ["update"], {
    "role_id": "tfApplyLogExclusions",
    "permissions": ["logging.exclusions.get", "storage.objects.get", "storage.objects.list",
                    "storage.buckets.setIamPolicy"]})  # fmt: skip
PROBE_WIDEN["change"]["before"] = {
    "role_id": "tfApplyLogExclusions",
    "permissions": ["logging.exclusions.get"],
}


def test_a_member_of_another_project_is_refused():
    assert set(_failing(_plan(PROBE_FOREIGN))) == {"bootstrap-grants"}
    same_name = dict(PROBE_FOREIGN, change=dict(PROBE_FOREIGN["change"], after=dict(
        PROBE_FOREIGN["change"]["after"], member=APPLY)))  # fmt: skip
    assert _failing(_plan(same_name)) == {}


def test_a_custom_role_widened_with_sensitive_permissions_is_refused():
    # genesis's roles can't change through the bootstrap at all, and the sensitive permissions are refused anyway
    assert set(_failing(_plan(PROBE_WIDEN))) == {"genesis-boundary", "bootstrap-grants"}
    for perm in ("storage.objects.get", "storage.buckets.setIamPolicy", "secretmanager.secrets.setIamPolicy",
                 "run.services.setIamPolicy", "artifactregistry.repositories.setIamPolicy"):  # fmt: skip
        assert guard.PERMISSION_DENY.match(perm), perm


def test_a_role_unknown_at_plan_is_refused_even_beside_a_new_custom_role():
    rc = _rc("google_project_iam_member.r", ["create"], {"role": None, "member": APPLY})
    rc["change"]["after_unknown"] = {"role": True}
    new_role = _rc("google_project_iam_custom_role.new", ["create"],
                   {"role_id": "tfApplyNew", "permissions": ["run.jobs.get"]})  # fmt: skip
    assert "bootstrap-grants" in _failing(_plan(rc, new_role))


def test_the_whole_probe_fails_and_render_shows_which_permissions_change():
    d = _plan(PROBE_FOREIGN, PROBE_WIDEN)
    failing = _failing(d)
    assert set(failing) == {"genesis-boundary", "bootstrap-grants"}
    assert "google_project_iam_member.x" in failing["bootstrap-grants"]
    out = guard.render(guard.load(json.dumps(d)), "bootstrap")
    assert "(permissions +storage.buckets.setIamPolicy +storage.objects.get +storage.objects.list)" in out


def test_errors_reads_bootstrap_addresses_with_a_slash():
    log = 'Error: denied\n  with google_project_iam_member.tf_plan["roles/browser"],\n  on iam.tf line 3\n'
    assert 'google_project_iam_member.tf_plan["roles/browser"]' in guard.errors_text(
        "apply", log, {}, "bootstrap"
    )
    assert 'tf_plan["roles/browser"]' not in guard.errors_text(
        "apply", log, {}
    )  # the main root's stays strict


def test_the_main_guard_still_refuses_role_keys_in_its_root():
    d = _plan(_rc('google_project_iam_member.x["roles/browser"]', ["update"], {"role": "roles/browser"}))
    with pytest.raises(guard.Unreadable):
        guard.render(guard.load(json.dumps(d)))


# --- expect: the genesis plan, exactly ----------------------------------------------------------------------------


FIRST_RUN = {"import": (True, ["no-op"]), "import~update": (True, ["update"]), "import~record": (True, ["update"]),
             "import+create+delete": (True, ["create", "delete"]), "create": (False, ["create"])}  # fmt: skip


def _genesis_plan(done: int = 0) -> list[dict]:
    """The genesis plan as its first run makes it; the first `done` lines as already applied (no-op, not importing)."""
    out = []
    for i, (act, address) in enumerate(_expected()):
        importing, acts = FIRST_RUN[act]
        if i < done:
            importing, acts = False, ["no-op"]
        rc = _rc(address, acts, {})
        if importing:
            rc["change"] |= {"importing": {"id": "x"}, "before": {}}  # an import reads the object first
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
    assert r.stdout == "PASS expected-changes: 63 expected, 63 to apply, 0 already in the state\n"


def test_a_wrong_genesis_plan_names_every_line_it_gets_wrong(tmp_path):
    """The guard refuses to print an address that contains a variable's value, and then hides the whole list. With the
    root's own variables in the plan, as Terraform writes them, each expected line can still be named when missing."""
    variables = dict(
        re.findall(r'variable "(\w+)" \{.*?default\s*=\s*"([^"]+)"', _code(GENESIS / "variables.tf"), re.S)
    )
    assert len(variables) > 8
    plan = _genesis_plan()
    for i, rc in enumerate(plan):
        doc = _plan(*plan[:i], *plan[i + 1 :])
        doc["variables"] = {k: {"value": v} for k, v in variables.items()}
        text, failed = guard.expect_text(
            (GENESIS / "expected-changes.txt").read_text(), guard.load(json.dumps(doc))
        )
        assert failed and rc["address"] in text, rc["address"]


def test_expect_resumes_after_a_partial_apply_and_says_when_nothing_is_left(tmp_path):
    r = _expect(_genesis_plan(done=20), tmp_path)
    assert r.returncode == 0 and r.stdout.endswith(": 63 expected, 43 to apply, 20 already in the state\n"), (
        r.stdout
    )
    r = _expect(_genesis_plan(done=63), tmp_path)
    assert r.returncode == 0 and ", 0 to apply," in r.stdout  # the workflow refuses this one


def test_an_imported_role_may_stay_unchanged_but_never_be_replaced(tmp_path):
    plan = _genesis_plan()
    i = next(
        n for n, rc in enumerate(plan) if rc["address"] == "google_project_iam_custom_role.tf_repository"
    )
    plan[i]["change"]["actions"] = ["no-op"]
    assert _expect(plan, tmp_path).returncode == 0
    plan[i]["change"]["actions"] = ["delete", "create"]
    assert _expect(plan, tmp_path).returncode == 1


LABEL = {"goog-terraform-provisioned": "true"}
BUCKET = {"name": "b", "location": "US", "labels": {}, "effective_labels": LABEL, "terraform_labels": {}}


@pytest.mark.parametrize(
    ("before", "after", "unknown", "ok"),
    [
        (BUCKET, dict(BUCKET, terraform_labels=LABEL), {}, True),  # what the provider plans for the bucket
        ({"role": "r", "member": "m"}, {"role": "r", "member": "m"}, {}, True),  # only marked sensitive
        (BUCKET, dict(BUCKET, terraform_labels=LABEL, location="EU"), {}, False),  # a real value too
        (BUCKET, dict(BUCKET, terraform_labels={"x": "y"}), {}, False),  # a label the bucket doesn't have
        (dict(BUCKET, effective_labels={}), dict(BUCKET, terraform_labels=LABEL), {}, False),  # a new label
        ({"role": "r"}, {"role": "owner"}, {}, False),
        (
            BUCKET,
            dict(BUCKET, terraform_labels=LABEL),
            {"soft_delete_policy": [{"effective_time": True}]},
            False,
        ),
        (None, BUCKET, {}, False),
    ],
)
@pytest.mark.parametrize(
    "importing", [True, False]
)  # the first run, and one resumed after the import was recorded
def test_an_import_terraform_calls_an_update_may_change_only_its_own_record(
    before, after, unknown, ok, importing, tmp_path
):
    plan = _genesis_plan()
    rc = next(rc for rc in plan if rc["address"] == "google_storage_bucket.tf_plans")
    rc["change"] |= {"before": before, "after": after, "after_unknown": unknown}
    if not importing:
        del rc["change"]["importing"]
    r = _expect(plan, tmp_path)
    assert r.returncode == (0 if ok else 1), r.stdout
    assert ok or "+update google_storage_bucket.tf_plans changes " in r.stdout
    if after.get("location") == "EU":  # a refusal names what differs, never its value
        assert "changes location, terraform_labels\n" in r.stdout and "EU" not in r.stdout


def test_the_guard_defines_each_module_name_once():
    """A second ATTRIBUTE further down once loosened what the scrubber prints in public plan comments."""
    names = re.findall(r"^([A-Z][A-Z_]+)\s*(?::[^=\n]+)?=[^=]", SCRIPT.read_text(), re.M)
    assert "ATTRIBUTE" in names and sorted(names) == sorted(set(names))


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
            c + [_rc("google_project_iam_custom_role.tf_other", ["update"], {})]
        ),  # an update not listed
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
        assert job["environment"] == wf["env"]["ENVIRONMENT"] == "terraform-apply"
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
    assert users == 8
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


PREFLIGHT = "The twelve objects genesis grants on exist"


@pytest.mark.parametrize(("code", "rc"), [("200", 0), ("404", 1), ("403", 1), ("500", 1)])
def test_genesis_refuses_unless_the_twelve_objects_it_grants_on_exist(tmp_path, code, rc):
    preflight = _steps(_wf("bootstrap-genesis.yml"), "plan")[PREFLIGHT]["run"]
    r = _run(preflight, tmp_path, {"GOOGLE_OAUTH_ACCESS_TOKEN": FAKE_TOKEN}, curl_code=code)
    assert r.returncode == rc, r.stdout + r.stderr
    assert r.stdout.count(f": {code}\n") == 12
    if rc:
        assert "missing or unreadable" in r.stdout and "Nothing was done" in r.stdout
    args = (tmp_path / "curl.args").read_text()
    urls = [a for a in args.splitlines() if a.startswith("https://")]
    assert len(urls) == 12
    assert sum("/serviceAccounts/registry-coffee-" in u for u in urls) == 8
    assert sum("/storage/v1/b/coffee-data-tracker-" in u for u in urls) == 3
    assert sum("/repositories/registry-coffee" in u for u in urls) == 1
    assert FAKE_TOKEN not in args  # curl reads it from a header file, never its arguments
    assert FAKE_TOKEN not in r.stdout + r.stderr
    assert not list((tmp_path / "rt").glob("*.hdr"))  # the header file is gone


def test_the_preflight_names_what_genesis_grants_on():
    """The twelve targets are the ones genesis's code grants on: the repository, granted_buckets, runtime_accounts,
    play_accounts and the deploy account."""
    text = _steps(_wf("bootstrap-genesis.yml"), "plan")[PREFLIGHT]["run"]
    iam = _code(GENESIS / "iam.tf")
    for suffix in re.findall(r'"\$\{var\.project_id\}-([a-z-]+)"', re.search(r"granted_buckets = \{(.*?)\}", iam,
                                                                                re.S).group(1)):  # fmt: skip
        assert suffix in text
    accounts = re.search(r"runtime_accounts\s*=\s*\{(.*?)\} :", iam, re.S).group(1)
    for suffix in re.findall(r'\}-([a-z-]+)"', accounts):
        assert f" {suffix} " in f" {text.split('for a in ')[1].split(';')[0]} ", suffix
    play = re.search(r"play_accounts\s*=\s*\{(.*?)\}\n", _code(GENESIS / "play.tf"), re.S).group(1)
    play_suffixes = re.findall(r"\{var\.service\}-([a-z-]+)@", play)
    assert sorted(play_suffixes) == ["play-keygen", "play-sign"]
    for suffix in play_suffixes:
        assert f" {suffix} " in f" {text.split('for a in ')[1].split(';')[0]} ", suffix
    assert " deploy " in text.split("for a in ")[1].split(";")[0]  # a member of deploy_acts_as_admin
    assert (
        _steps(_wf("bootstrap-genesis.yml"), "apply")["The twelve objects genesis grants on still exist"][
            "run"
        ]
        == text
    )


SQL_REPORT = "Say whether the admin's database and its IAM user exist"


@pytest.mark.parametrize(
    ("code", "body", "says"),
    [
        ("200", {"items": [{"name": "admin"}, {"name": "registry-coffee-admin-run@coffee-data-tracker.iam"}]}, "exists"),
        ("200", {"items": [{"name": "postgres"}]}, "missing: drop its import block"),
        ("200", {}, "missing: drop its import block"),
        ("403", {}, "unknown (the read answered 403)"),
    ],
    ids=["both", "neither", "empty", "denied"],
)  # fmt: skip
def test_genesis_says_whether_the_admins_database_and_user_exist_and_never_stops_on_it(
    tmp_path, code, body, says
):
    step = _steps(_wf("bootstrap-genesis.yml"), "plan")[SQL_REPORT]["run"]
    bindir = tmp_path / "sql"
    bindir.mkdir()
    (tmp_path / "body.json").write_text(json.dumps(body))
    (tmp_path / "summary").write_text("")
    (bindir / "curl").write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$@" >> "$FAKE/args"\n'
        'while [ $# -gt 0 ]; do [ "$1" != -o ] || cp "$FAKE/body.json" "$2"; shift; done\nprintf "%s" "$CODE"\n'
    )
    (bindir / "curl").chmod(0o755)
    r = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step], capture_output=True, text=True, cwd=tmp_path,
        env={"PATH": f"{bindir}:{os.environ['PATH']}", "FAKE": str(tmp_path), "CODE": code, "RUNNER_TEMP": str(tmp_path),
             "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "PROJECT": "coffee-data-tracker",
             "GOOGLE_OAUTH_ACCESS_TOKEN": FAKE_TOKEN},
    )  # fmt: skip
    assert r.returncode == 0, r.stdout + r.stderr
    lines = [ln for ln in (tmp_path / "summary").read_text().splitlines() if ln.startswith("- ")]
    assert [ln.split(":")[0] for ln in lines] == ["- google_sql_database.admin", "- google_sql_user.admin"]
    assert all(says in ln for ln in lines), lines
    args = (tmp_path / "args").read_text()
    assert "-X" not in args.split() and "POST" not in args  # reads only
    assert FAKE_TOKEN not in args + r.stdout + r.stderr
    assert not list(tmp_path.glob("*.hdr")) and not (tmp_path / "sql.json").exists()


def test_genesis_refuses_a_plan_with_nothing_left_to_apply():
    plan = _steps(_wf("bootstrap-genesis.yml"), "plan")[
        "Plan, and check it is exactly the expected change set"
    ]["run"]
    assert "grep -q ', 0 to apply,' \"$RUNNER_TEMP/expect.txt\"" in plan
    assert "genesis is done" in plan


def test_one_token_does_the_run_and_is_revoked_whatever_happens():
    """The plan job keeps the token only when a plan now waits for approval 2; the apply job always revokes it."""
    wf = _wf("bootstrap-genesis.yml")
    for job, name, when in (
        ("plan", "Revoke the token, unless the plan now waits for approval 2", "${{ !success() }}"),
        ("apply", "Revoke the token", "always()"),
    ):
        steps = wf["jobs"][job]["steps"]
        assert steps[-1]["name"] == name and steps[-1]["if"] == when, job
        assert "oauth2.googleapis.com/revoke" in steps[-1]["run"]
    assert wf["env"]["MIN_TOKEN_SECONDS"] == "1200"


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
    assert apply["jobs"]["apply"]["environment"] == apply["env"]["ENVIRONMENT"] == "terraform-apply"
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


def test_the_main_plan_account_writes_no_other_roots_plans():
    """The main root's plan account saves plans in the plans bucket, but never under bootstrap/ or genesis/, where an
    apply job would take its object for theirs."""
    iam = _code(GENESIS / "iam.tf")
    body = re.search(
        r'resource "google_storage_bucket_iam_member" "tf_plan_plans" \{(.*?)^\}', iam, re.S | re.M
    )
    assert body and "expression = local.plan_plans_condition" in body.group(1)
    cond = re.search(r'plan_plans_condition = "(.*)"', iam).group(1)
    assert (
        "!resource.name.startsWith(" in cond
        and "/objects/bootstrap/')" in cond
        and "/objects/genesis/')" in cond
    )


def test_the_plans_grant_is_replaced_new_binding_first():
    """create_before_destroy: the conditioned grant exists before the unconditioned one goes, so a run stopped between
    them resumes (the old one is left deposed, and the next plan deletes it) and the plan account never loses access."""
    iam = _code(GENESIS / "iam.tf")
    body = re.search(
        r'resource "google_storage_bucket_iam_member" "tf_plan_plans" \{(.*?)^\}', iam, re.S | re.M
    )
    assert re.search(r"lifecycle \{\s*create_before_destroy = true\s*\}", body.group(1))
    assert ("import+create+delete", "google_storage_bucket_iam_member.tf_plan_plans") in _expected()


def _resume(plan: list[dict], address: str, rc_update: dict, change_update: dict) -> list[dict]:
    i = next(n for n, rc in enumerate(plan) if rc["address"] == address)
    plan[i].update(rc_update)
    plan[i]["change"].update(change_update)
    return plan


def test_a_resumed_run_accepts_what_a_partial_apply_leaves(tmp_path):
    done = 30  # the first 30 lines applied, the rest as a first run would plan them
    # a role imported, its update failed: the next plan shows a plain update
    plan = _genesis_plan(done=done)
    _resume(plan, "google_project_iam_custom_role.tf_bucket_reader", {}, {"actions": ["update"]})
    r = _expect(plan, tmp_path)
    assert r.returncode == 0, r.stdout
    # the plans grant's new binding made, the old one left deposed: the plan shows the new one unchanged and the
    # deposed one's delete, under the same address
    plan = _genesis_plan(done=done)
    old = next(rc for rc in plan if rc["address"] == "google_storage_bucket_iam_member.tf_plan_plans")
    old["change"].update(actions=["no-op"], importing=None)
    deposed = _rc(old["address"], ["delete"], None, deposed="00000001")
    r = _expect(plan + [deposed], tmp_path)
    assert r.returncode == 0, r.stdout
    assert ", 0 to apply," not in r.stdout  # the delete is still to do
    # a create that failed part way: tainted, replaced
    plan = _genesis_plan(done=done)
    _resume(plan, "google_service_account.tf_boot", {"action_reason": "replace_because_tainted"},
            {"actions": ["delete", "create"]})  # fmt: skip
    assert _expect(plan, tmp_path).returncode == 0


@pytest.mark.parametrize(
    ("address", "rc_update", "change_update"),
    [
        ("google_service_account.tf_boot", {}, {"actions": ["delete", "create"]}),  # a replace not from a taint
        ("google_service_account.tf_plan", {}, {"actions": ["update"], "importing": None}),  # an import line updated
        ("google_iam_workload_identity_pool.tf_plan", {"deposed": "1"}, {"actions": ["delete"], "importing": None}),
        ("google_project_iam_custom_role.tf_bucket_reader", {"action_reason": "replace_because_tainted"},
         {"actions": ["delete", "create"], "importing": None}),  # a role is never replaced
    ],
)  # fmt: skip
def test_a_resumed_run_refuses_anything_else(tmp_path, address, rc_update, change_update):
    plan = _resume(_genesis_plan(), address, rc_update, change_update)
    r = _expect(plan, tmp_path)
    assert r.returncode == 1 and r.stdout.startswith("FAIL expected-changes"), r.stdout
