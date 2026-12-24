"""The admin's job list and its Terraform grants agree: admin/jobs.py JOB_NAMES (every job an action can start) is
exactly local.admin_jobs in src/terraform/admin_control.tf (the jobs the admin's account may run with overrides),
and each is a job in local.ingest_jobs. A job added to one and not the other fails here, not in production."""

import re
from pathlib import Path

import pytest

from admin import jobs

TF = Path(__file__).parents[1] / "src" / "terraform"


def test_the_jobs_the_admin_starts_are_the_jobs_it_may_start():
    control = (TF / "admin_control.tf").read_text()
    block = re.search(r"admin_jobs = toset\(\[(.*?)\]\)", control, re.S).group(1)
    granted = set(re.findall(r'"([a-z0-9-]+)"', block))
    assert granted == set(jobs.JOB_NAMES)
    ingestion = (TF / "ingestion.tf").read_text()
    defined = set(re.findall(r'^\s+"([a-z0-9-]+)"\s+=\s+\{', ingestion, re.M))
    assert granted <= defined, granted - defined
    assert "discover" not in granted and "probe" not in granted
    # Pull now's job: the places the owner flagged, by name (pull --only), never the registry's whole probe.
    pulls = [s for a in jobs.ACTIONS.values() for s in a.steps(jobs._SAMPLE) if s.job == "pull"]
    assert pulls and all(
        s.args and s.args[0].startswith("rc=0; coffeedata pull --only a.example ") for s in pulls
    )
    # The job's whole block, one line or several (`"pull" = { ... }`), with Terraform's alignment spaces collapsed.
    job = re.search(r'^\s+"pull"\s+=\s+\{(.*?)\}\s*$', ingestion, re.M | re.S)
    assert job, "no pull job in ingestion.tf"
    block = " ".join(job.group(1).split())
    assert 'args = ["coffeedata pull --help"]' in block and "retries = 0" in block


def test_the_publish_job_does_nothing_without_the_admins_arguments():
    ingestion = (TF / "ingestion.tf").read_text()
    line = next(x for x in ingestion.splitlines() if x.strip().startswith('"publish"'))
    assert 'args = ["publish-release", "--help"]' in line and "retries = 0" in line


def test_the_main_root_grants_the_admin_no_project_iam():
    """The admin account's Cloud SQL project grants (client, instanceUser) are the bootstrap root's, applied by the
    owner: the GitHub pipeline, which applies this root, never writes project IAM for it."""
    for name in ("admin.tf", "admin_control.tf"):
        code = "\n".join(line.split("#", 1)[0] for line in (TF / name).read_text().splitlines())
        assert 'resource "google_project_iam_member"' not in code, name
        assert "google_project_iam_member." not in code, name


# --- admin_enabled and the control plane (admin.tf's switch; tests/test_admin.py has the service's side) -----------


def _create(address: str, rtype: str, after: dict, unknown: dict | None = None) -> dict:
    return {
        "address": address,
        "type": rtype,
        "name": address.split(".")[1].split("[")[0],
        "mode": "managed",
        "change": {"actions": ["create"], "before": None, "after": after, "after_unknown": unknown or {}},
    }


M = "module.admin_control[0]."
# What `terraform plan` shows for admin_control.tf's own resources with admin_enabled off: the Cloud SQL API and the
# job grants; the alert on every write names the service and waits for the switch. Invented values; what Terraform
# learns only at apply is unknown, as in a real plan.
CONTROL_PLAN_OFF = [
    _create("google_project_service.admin_sqladmin", "google_project_service",
            {"service": "sqladmin.googleapis.com", "disable_on_destroy": False}),
    *[_create(f'google_cloud_run_v2_job_iam_member.admin["{job}-{k}"]', "google_cloud_run_v2_job_iam_member",
              {"location": "us-central1", "role": role}, {"member": True, "name": True})
      for job in sorted(jobs.JOB_NAMES)
      for k, role in (("executor", "roles/run.jobsExecutorWithOverrides"), ("viewer", "roles/run.viewer"))],
]  # fmt: skip
# The control plane (modules/admin_control), as a plan with admin_control_plane on would create it.
MODULE_PLAN = [
    _create(M + "google_sql_database_instance.admin", "google_sql_database_instance",
            {"name": "registry-coffee-admin", "database_version": "POSTGRES_16", "deletion_protection": True,
             "clone": [], "restore_backup_context": [],
             "settings": [{"edition": "ENTERPRISE", "tier": "db-f1-micro",
                           "database_flags": [{"name": "cloudsql.iam_authentication", "value": "on"}],
                           "ip_configuration": [{"ipv4_enabled": True, "authorized_networks": [],
                                                 "ssl_mode": "TRUSTED_CLIENT_CERTIFICATE_REQUIRED"}]}]},
            {"master_instance_name": True, "instance_type": True, "connection_name": True}),
    _create(M + "google_sql_database.admin", "google_sql_database",
            {"name": "admin", "instance": "registry-coffee-admin"}),
    _create(M + "google_sql_user.admin", "google_sql_user",
            {"type": "CLOUD_IAM_SERVICE_ACCOUNT", "instance": "registry-coffee-admin", "password": None,
             "password_policy": [], "database_roles": ["cloudsqlsuperuser"]}, {"name": True}),
    *[_create(M + f"google_storage_bucket.admin_{b}", "google_storage_bucket",
              {"name": f"coffee-data-tracker-admin-{b}", "location": "US-CENTRAL1", "force_destroy": False,
               "uniform_bucket_level_access": True, "public_access_prevention": "enforced"})
      for b in ("state", "snapshots")],
    *[_create(M + f'google_storage_bucket_iam_member.admin_{b}["{k}"]', "google_storage_bucket_iam_member",
              {"bucket": f"coffee-data-tracker-admin-{b}", "role": role}, {"member": True})
      for b in ("state", "snapshots")
      for k, role in (("creator", "roles/storage.objectCreator"), ("viewer", "roles/storage.objectViewer"))],
    _create(M + "google_storage_bucket_iam_member.ingest_snapshots", "google_storage_bucket_iam_member",
            {"bucket": "coffee-data-tracker-admin-snapshots", "role": "roles/storage.objectViewer"},
            {"member": True}),
]  # fmt: skip
for _rc in MODULE_PLAN:
    _rc["module_address"] = "module.admin_control[0]"
    _rc["name"] = _rc["address"].removeprefix(M).split(".")[1].split("[")[0]
# The one more that the PR turning admin_enabled on adds from this file.
CONTROL_PLAN_SWITCH = [
    _create("google_monitoring_alert_policy.admin_writes[0]", "google_monitoring_alert_policy",
            {"display_name": "admin.registry.coffee: a write", "combiner": "OR",
             "conditions": [{"condition_matched_log": [
                 {"filter": 'resource.type="cloud_run_revision" AND '
                            'resource.labels.service_name="registry-coffee-admin" AND '
                            'jsonPayload.event="admin_write"'}]}]},
            {"notification_channels": True, "name": True}),
]  # fmt: skip
# The instance's configuration block, as the plan JSON carries it (a later guard reads it for a replica's source).
CONTROL_CONFIGURATION = {
    "root_module": {
        "module_calls": {
            "admin_control": {
                "module": {
                    "resources": [
                        {
                            "address": "google_sql_database_instance.admin",
                            "type": "google_sql_database_instance",
                            "expressions": {"name": {}, "database_version": {}, "settings": [{}]},
                        }
                    ]
                }
            }
        }
    }
}


def _code(name: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in (TF / name).read_text().splitlines())


def test_only_the_write_alert_waits_for_admin_enabled_in_the_control_plane():
    """The alert on every write names the service, so it is made with it. The Cloud SQL API and the job grants need
    no secret value: the first apply, with the switch off, makes them. Nothing in admin_control.tf reads the service
    itself."""
    code = _code("admin_control.tf")
    declared = set(re.findall(r'^resource "(\w+)" "(\w+)"', code, re.M))
    gated = set(re.findall(r'^resource "(\w+)" "(\w+)" \{\n  count = local\.admin_count\n', code, re.M))
    assert gated == {("google_monitoring_alert_policy", "admin_writes")}
    assert declared == {(rc["type"], rc["name"]) for rc in CONTROL_PLAN_OFF + CONTROL_PLAN_SWITCH}
    assert {(rc["type"], rc["name"]) for rc in CONTROL_PLAN_SWITCH} == gated
    assert "google_cloud_run_v2_service.admin" not in code
    assert 'service_name=\\"${local.admin_service}\\"' in code
    # The service's own references to the control plane are to resources that always exist.
    service = _code("admin.tf").split('resource "google_cloud_run_v2_service" "admin"', 1)[1]
    service = service.split("\nresource ", 1)[0]
    for ref in re.findall(r"google_\w+\.\w+(?:\[\w+\])?", service):
        assert not ref.startswith("google_monitoring_alert_policy"), ref


@pytest.mark.parametrize("state", ["off", "forget", "switched-on", "on-from-the-start"])
def test_the_plan_guard_passes_the_whole_admin_plan_with_the_switch_off_and_on(state):
    """scripts/tf_plan_guard.py over admin.tf's and admin_control.tf's plans together, added to the guard's own good
    plan, in each state: the first apply (both switches off), the plan that forgets the control plane's old root
    addresses, the PR that turns admin_control_plane and admin_enabled on (the module's resources with them), and
    all of it at once."""
    from tests.test_admin import ADMIN_PLAN_OFF, ADMIN_PLAN_SWITCH, plan_guard_results
    from tests.test_tf_plan_guard import ALLOWED_FORGETS

    off, switch = ADMIN_PLAN_OFF + CONTROL_PLAN_OFF, ADMIN_PLAN_SWITCH + CONTROL_PLAN_SWITCH + MODULE_PLAN
    changes = {
        "off": off,
        "forget": off + ALLOWED_FORGETS,
        "switched-on": switch,
        "on-from-the-start": off + switch,
    }[state]
    results = plan_guard_results(changes, CONTROL_CONFIGURATION)
    assert results and all(bad == [] for bad in results.values()), results


# --- admin_control_plane: the control plane, off and forgotten (admin_control.tf, modules/admin_control) ----------

MODULE = TF / "modules" / "admin_control"


def _module_code() -> str:
    return "\n".join(
        line.split("#", 1)[0] for tf in sorted(MODULE.glob("*.tf")) for line in tf.read_text().splitlines()
    )


def _removed(code: str) -> dict[str, str]:
    """Each removed block's `from`, with its body."""
    return {
        m.group(1): m.group(0)
        for m in re.finditer(r"^removed \{\n  from = ([\w.]+)\n(.*?)^\}", code, re.M | re.S)
    }


def test_the_control_plane_is_a_module_behind_a_switch_that_waits_for_genesis():
    """The instance, database, user, both buckets and their grants are the module's, made only with
    admin_control_plane on. It is off by default and in ci.tfvars, which every CI plan loads: genesis and the
    bootstrap must grant the plan and apply accounts these objects first, or every plan of main fails (a PR of its own
    turns it on, docs/admin/README.md)."""
    module = _module_code()
    assert set(re.findall(r'^resource "(\w+)" "(\w+)"', module, re.M)) == {
        ("google_sql_database_instance", "admin"),
        ("google_sql_database", "admin"),
        ("google_sql_user", "admin"),
        ("google_storage_bucket", "admin_state"),
        ("google_storage_bucket_iam_member", "admin_state"),
        ("google_storage_bucket", "admin_snapshots"),
        ("google_storage_bucket_iam_member", "admin_snapshots"),
        ("google_storage_bucket_iam_member", "ingest_snapshots"),
    }
    assert {(rc["type"], rc["name"]) for rc in MODULE_PLAN} == set(
        re.findall(r'^resource "(\w+)" "(\w+)"', module, re.M)
    )
    root = "\n".join(_code(f.name) for f in sorted(TF.glob("*.tf")))
    for kind in ("google_sql_database_instance", "google_sql_database", "google_sql_user"):
        assert f'resource "{kind}"' not in root, kind
    assert not re.search(
        r'resource "google_storage_bucket(_iam_member)?" "(admin_\w+|ingest_snapshots)"', root
    )
    call = re.search(r'^module "admin_control" \{\n(.*?)^\}', _code("admin_control.tf"), re.M | re.S).group(1)
    assert 'source = "./modules/admin_control"' in call
    assert "count  = var.admin_control_plane ? 1 : 0" in call
    variables = _code("variables.tf")
    assert re.search(
        r'variable "admin_control_plane" \{[^}]*type\s*=\s*bool[^}]*default\s*=\s*false', variables, re.S
    )
    tfvars = (TF / "ci.tfvars").read_text()
    (plane,) = re.findall(r"^\s*admin_control_plane\s*=\s*(true|false)\s*$", tfvars, re.M)
    (enabled,) = re.findall(r"^\s*admin_enabled\s*=\s*(true|false)\s*$", tfvars, re.M)
    # On only once genesis has run, and the service only on top of it (docs/admin/README.md, Deploying).
    assert plane == "false" or (TF / "genesis/APPLIED").exists()
    assert enabled == "false" or plane == "true"


# What each import block must adopt (admin_control.tf), with the project and service CI plans: the provider's import
# ids for the live objects, at the module's addresses. Every resource instance the module declares, and nothing else.
P, S = "coffee-data-tracker", "registry-coffee"
ADMIN_SA = f"{S}-admin-run@{P}.iam.gserviceaccount.com"
INGEST_SA = f"{S}-ingest@{P}.iam.gserviceaccount.com"
EXPECTED_IMPORTS = {
    M + "google_sql_database_instance.admin": f"projects/{P}/instances/{S}-admin",
    M + "google_sql_database.admin": f"projects/{P}/instances/{S}-admin/databases/admin",
    M + "google_sql_user.admin": f"{P}/{S}-admin/{S}-admin-run@{P}.iam",
    M + "google_storage_bucket.admin_state": f"{P}-admin-state",
    M + "google_storage_bucket.admin_snapshots": f"{P}-admin-snapshots",
    M + 'google_storage_bucket_iam_member.admin_state["creator"]':
        f"b/{P}-admin-state roles/storage.objectCreator serviceAccount:{ADMIN_SA}",
    M + 'google_storage_bucket_iam_member.admin_state["viewer"]':
        f"b/{P}-admin-state roles/storage.objectViewer serviceAccount:{ADMIN_SA}",
    M + 'google_storage_bucket_iam_member.admin_snapshots["creator"]':
        f"b/{P}-admin-snapshots roles/storage.objectCreator serviceAccount:{ADMIN_SA}",
    M + 'google_storage_bucket_iam_member.admin_snapshots["viewer"]':
        f"b/{P}-admin-snapshots roles/storage.objectViewer serviceAccount:{ADMIN_SA}",
    M + "google_storage_bucket_iam_member.ingest_snapshots":
        f"b/{P}-admin-snapshots roles/storage.objectViewer serviceAccount:{INGEST_SA}",
}  # fmt: skip


def _render(expr: str, values: dict[str, str]) -> str:
    """An import id as Terraform renders it, for the few forms admin_control.tf uses: a quoted template of var. and
    local. references and one trimsuffix(), or a bare local reference."""
    expr = expr.strip()
    if not expr.startswith('"'):
        return values[expr]

    def ref(m: re.Match) -> str:
        inner = m.group(1)
        call = re.fullmatch(r'trimsuffix\(([\w.]+), "([^"]+)"\)', inner)
        if call:
            return values[call.group(1)].removesuffix(call.group(2))
        return values[inner]

    return re.sub(r"\$\{([^}]+)\}", ref, expr[1:-1])


def test_each_live_object_of_the_control_plane_is_imported_at_its_module_address_with_its_provider_id():
    code = _code("admin_control.tf")
    values = {"var.project_id": P, "var.service": S}
    locals_block = re.search(r"^locals \{\n  admin_control_import(.*?)^\}", code, re.M | re.S)
    assert locals_block, "admin_control.tf's import locals"
    for name, expr in re.findall(r"^\s+(admin_import_\w+)\s*=\s*(.+)$", locals_block.group(0), re.M):
        if expr.startswith("{"):
            for k, v in re.findall(r'(\w+)\s*=\s*("[^"]+")', expr):
                values[f"local.{name}.{k}"] = _render(v, values)
        else:
            values[f"local.{name}"] = _render(expr, values)
    assert re.search(
        r'^\s+admin_control_import\s*=\s*var\.admin_control_plane \? toset\(\["on"\]\) : toset\(\[\]\)$',
        code,
        re.M,
    )
    blocks = re.findall(r"^import \{\n(.*?)^\}", code, re.M | re.S)
    found = {}
    for body in blocks:
        fields = dict(re.findall(r"^\s+(for_each|to|id)\s+=\s+(.+)$", body, re.M))
        assert fields.get("for_each") == "local.admin_control_import", (
            body
        )  # nothing imported with the switch off
        assert fields["to"] not in found, fields["to"]
        found[fields["to"]] = _render(fields["id"], values)
    # Neither the database nor its user was ever in the state: genesis says whether each exists, and the PR that turns
    # the switch on drops the import of one that doesn't.
    may_go = {M + "google_sql_database.admin", M + "google_sql_user.admin"}
    assert found.items() <= EXPECTED_IMPORTS.items()
    assert EXPECTED_IMPORTS.keys() - found.keys() <= may_go
    # Only this file imports, and only into the module.
    others = "\n".join(_code(f.name) for f in sorted(TF.glob("*.tf")) if f.name != "admin_control.tf")
    assert not re.search(r"^import \{", others, re.M)
    assert not re.search(r"^import \{", _module_code(), re.M)


def _imported(rc: dict, actions: list[str]) -> dict:
    """A planned create, as the same resource adopted instead: importing, with no-op or update in place."""
    out = {**rc, "change": {**rc["change"], "actions": actions, "importing": {"id": "invented"}}}
    out["change"]["before"] = dict(rc["change"]["after"])
    return out


def test_the_plan_guard_passes_the_adoption_and_refuses_a_replace_of_the_instance():
    """The plan this PR's switch makes, once the accounts can read: the module's resources imported, unchanged or
    updated in place. A replace of the imported instance (a setting that forces a new one) is refused."""
    from tests.test_admin import ADMIN_PLAN_OFF, plan_guard_results

    adopted = [_imported(rc, ["no-op"] if i % 2 else ["update"]) for i, rc in enumerate(MODULE_PLAN)]
    results = plan_guard_results(ADMIN_PLAN_OFF + CONTROL_PLAN_OFF + adopted, CONTROL_CONFIGURATION)
    assert results and all(bad == [] for bad in results.values()), results
    replaced = [_imported(MODULE_PLAN[0], ["delete", "create"]), *adopted[1:]]
    results = plan_guard_results(ADMIN_PLAN_OFF + CONTROL_PLAN_OFF + replaced, CONTROL_CONFIGURATION)
    assert results["no-delete-or-replace"] == [M + "google_sql_database_instance.admin"]


def test_the_secrets_writer_adds_versions_to_the_three_admin_secrets_only():
    """admin-secrets.yml's account (made by genesis, genesis/admin_secrets.tf) may add versions to and read the
    metadata of the admin's three secrets: never a value, never another secret, nothing project-wide."""
    code = _code("admin.tf")
    block = re.search(
        r'^resource "google_secret_manager_secret_iam_member" "admin_secrets_writer" \{\n(.*?)^\}',
        code,
        re.M | re.S,
    ).group(1)
    assert "setproduct(sort(keys(local.admin_secrets)), keys(local.admin_secrets_writer_roles))" in block
    # Only with the control plane on: before genesis the account doesn't exist, and a grant to it fails the apply.
    assert re.search(r"\n    if var\.admin_control_plane\n  \}", block)
    assert "secret_id = google_secret_manager_secret.admin[each.value.secret].id" in block
    assert (
        'member    = "serviceAccount:${var.service}-admin-secrets@${var.project_id}.iam.gserviceaccount.com"'
        in block
    )
    roles = re.search(r"admin_secrets_writer_roles = \{(.*?)\}", code, re.S).group(1)
    assert dict(re.findall(r'(\w+)\s*=\s*"([^"]+)"', roles)) == {
        "add_version": "roles/secretmanager.secretVersionAdder",
        "metadata": "roles/secretmanager.viewer",
    }
    secrets = re.search(r"admin_secrets = \{(.*?)\}", code, re.S).group(1)
    assert re.findall(r"^\s+(\w+)\s*=", secrets, re.M) == [
        "ADMIN_SESSION_SECRET",
        "ADMIN_ENROLL_TOKEN",
        "ADMIN_HF_TOKEN",
    ]
    # The account appears nowhere else in the main root: no other grant, and this root never makes it.
    root = "\n".join(_code(f.name) for f in sorted(TF.glob("*.tf")))
    assert root.count("-admin-secrets@") == 1
    assert '"${var.service}-admin-secrets"' not in root


def test_the_deploy_account_may_deploy_the_admin_service_and_only_genesis_lets_it_act_as_the_admin():
    """deploy-admin needs two grants, each on one resource: Cloud Run Developer on the admin's service (here, which the
    plan guard allows) and acting as the admin's account (genesis; the guard refuses it in this root's plan)."""
    from tests.test_admin import ADMIN_PLAN_OFF, plan_guard_results

    block = re.search(
        r'^resource "google_cloud_run_v2_service_iam_member" "admin_deploy" \{\n(.*?)^\}',
        _code("admin.tf"),
        re.M | re.S,
    ).group(1)
    assert "count = local.admin_count" in block
    assert "google_cloud_run_v2_service.admin[0].name" in block and '"roles/run.developer"' in block
    assert "google_service_account.deploy.email" in block
    genesis = (TF / "genesis/iam.tf").read_text()
    acts = re.search(
        r'^resource "google_service_account_iam_member" "deploy_acts_as_admin" \{\n(.*?)^\}',
        genesis,
        re.M | re.S,
    ).group(1)
    assert 'local.runtime_accounts["admin"]' in acts and '"roles/iam.serviceAccountUser"' in acts
    assert '"serviceAccount:${var.service}-deploy@${var.project_id}.iam.gserviceaccount.com"' in acts

    def grant(kind: str, label: str, role: str, **on) -> dict:
        after = {"role": role, "member": f"serviceAccount:{S}-deploy@{P}.iam.gserviceaccount.com", **on}
        return {
            "address": f"{kind}.{label}", "mode": "managed", "type": kind, "name": label,
            "change": {"actions": ["create"], "before": None, "after": after, "after_unknown": {}},
        }  # fmt: skip

    ok = grant(
        "google_cloud_run_v2_service_iam_member", "admin_deploy", "roles/run.developer", name=f"{S}-admin"
    )
    results = plan_guard_results([*ADMIN_PLAN_OFF, ok], {})
    assert results and all(bad == [] for bad in results.values()), results
    refused = grant(
        "google_service_account_iam_member", "deploy_acts_as_admin", "roles/iam.serviceAccountUser",
        service_account_id=f"projects/{P}/serviceAccounts/{ADMIN_SA}",
    )  # fmt: skip
    results = plan_guard_results([*ADMIN_PLAN_OFF, refused], {})
    assert ["google_service_account_iam_member.deploy_acts_as_admin"] in results.values()


def test_the_old_root_addresses_are_forgotten_never_destroyed_and_the_guard_allows_exactly_those():
    """One removed block per old root address, each with destroy = false; the guard's FORGET_ALLOWED is the same
    eight; each names a resource the module declares (the same type and name)."""
    from tests.test_tf_plan_guard import guard

    removed = _removed(_code("admin_control.tf"))
    assert set(removed) == guard.FORGET_ALLOWED
    for address, block in removed.items():
        assert re.search(r"lifecycle \{\s*destroy = false\s*\}", block), address
    declared = {f"{t}.{n}" for t, n in re.findall(r'^resource "(\w+)" "(\w+)"', _module_code(), re.M)}
    assert set(removed) == declared
    # Nowhere else in the root.
    others = "\n".join(_code(f.name) for f in sorted(TF.glob("*.tf")) if f.name != "admin_control.tf")
    assert not _removed(others)


def test_admin_enabled_needs_the_control_plane():
    """The service reads its database, user and buckets from the module: with admin_enabled on and the control plane
    off its plan fails on the precondition, never a service with empty settings."""
    service = (
        _code("admin.tf")
        .split('resource "google_cloud_run_v2_service" "admin"', 1)[1]
        .split("\nresource ", 1)[0]
    )
    assert re.search(r"precondition \{\s*condition\s*=\s*var\.admin_control_plane\s", service)
    for env in ("db_instance", "db_user", "db_name", "state_bucket", "snapshots_bucket"):
        assert f"one(module.admin_control[*].{env})" in service, env
    assert "module.admin_control" in service.split("depends_on", 1)[1]


def test_the_build_job_mounts_the_snapshots_only_with_the_control_plane():
    """Off: no job has the snapshot volume, its mount or COFFEEDATA_SNAPSHOTS (the weekly build reads the served
    snapshot from the lake); on: the build job, from the module's bucket."""
    ingestion = _code("ingestion.tf")
    assert 'snapshot_jobs = var.admin_control_plane ? toset(["build"]) : toset([])' in ingestion
    assert (
        "contains(local.snapshot_jobs, each.key) ? module.admin_control[*].snapshots_bucket : []" in ingestion
    )
    assert "google_storage_bucket.admin_snapshots" not in ingestion
    assert "google_storage_bucket_iam_member.ingest_snapshots" not in ingestion


def test_the_root_needs_a_terraform_that_forgets_without_refreshing():
    """admin_control.tf's removed blocks must not refresh the objects they forget (the plan account can't read them):
    Terraform does so only from 1.9.3 (hashicorp/terraform#35458)."""
    provider = (TF / "provider.tf").read_text()
    assert re.search(r'required_version\s*=\s*"~> 1\.9, >= 1\.9\.3"', provider)
