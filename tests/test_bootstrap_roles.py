"""The pipeline's custom roles (all defined in genesis, granted by the bootstrap) hold exactly these permissions: a change to one is a change to what
GitHub's plan or apply accounts may do, so it shows up here and in review, not only in a plan.

The apply account reads (it holds no push, tag or delete permission) the image repository's images: Cloud Run
resolves a job's or the usage service's image as the account that deploys it, and without `downloadArtifacts` every
`google_cloud_run_v2_job` update failed with `Docker-GetManifest permission_denied`. Cloud Run's "Create jobs" page
asks the deployer for Artifact Registry Reader on the image's repository: `tfApplyRepository` holds that role's
repository-scoped read permissions, on that one repository only.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src/terraform/bootstrap"
IAM = ROOT / "iam.tf"
GENESIS_IAM = ROOT.parent / "genesis/iam.tf"  # every custom role
ROLE = re.compile(r'role_id\s*=\s*"(\w+)"[^}]*?permissions\s*=\s*\[([^\]]*)\]', re.S)
RESOURCE = re.compile(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', re.M | re.S)

# roles/artifactregistry.reader's permissions at repository scope (IAM roles reference, Artifact Registry), less
# repositories.list (checked on the location), exportArtifacts and the Maven, npm and Python reads; plus the repository's settings and IAM. Nothing that writes
# an image, a tag, a file or a package, or deletes anything.
REPOSITORY_READ = [
    "artifactregistry.attachments.get",
    "artifactregistry.attachments.list",
    "artifactregistry.dockerimages.get",
    "artifactregistry.dockerimages.list",
    "artifactregistry.files.download",
    "artifactregistry.files.get",
    "artifactregistry.files.list",
    "artifactregistry.packages.get",
    "artifactregistry.packages.list",
    "artifactregistry.repositories.downloadArtifacts",
    "artifactregistry.repositories.get",
    "artifactregistry.repositories.listEffectiveTags",
    "artifactregistry.repositories.listTagBindings",
    "artifactregistry.repositories.readViaVirtualRepository",
    "artifactregistry.rules.get",
    "artifactregistry.rules.list",
    "artifactregistry.tags.get",
    "artifactregistry.tags.list",
    "artifactregistry.versions.get",
    "artifactregistry.versions.list",
]
REPOSITORY_SETTINGS = [
    "artifactregistry.repositories.getIamPolicy",
    "artifactregistry.repositories.setIamPolicy",
    "artifactregistry.repositories.update",
]


# hashicorp/google 6.50.0's calls for google_sql_database_instance, google_sql_database and google_sql_user, mapped by
# Cloud SQL's "IAM permissions" table: instances.get (read, and every operation wait), instances.patch (get + update);
# databases.get / insert / patch (get + update); users.list (the user's read) / insert / update. The instance exists
# (the owner's last shell apply made it), so no instances.create; nothing deletes, exports, imports, clones, connects,
# logs in or runs SQL.
CLOUD_SQL_APPLY = [
    "cloudsql.databases.create",
    "cloudsql.databases.get",
    "cloudsql.databases.update",
    "cloudsql.instances.get",
    "cloudsql.instances.update",
    "cloudsql.users.create",
    "cloudsql.users.list",
    "cloudsql.users.update",
]
CLOUD_SQL_PLAN = ["cloudsql.databases.get", "cloudsql.instances.get", "cloudsql.users.list"]
MAIN = ROOT.parent


def _roles(genesis: bool = True) -> dict[str, list[str]]:
    code = IAM.read_text() + ("\n" + GENESIS_IAM.read_text() if genesis else "")
    roles = {rid: sorted(re.findall(r'"([^"]+)"', body)) for rid, body in ROLE.findall(code)}
    declared = len(re.findall(r'^resource "google_project_iam_custom_role"', code, re.M))
    # A role the pattern can't read (permissions before role_id, a non-literal list) must fail, not be skipped.
    assert len(roles) == declared, f"parsed {sorted(roles)} of {declared} custom roles"
    return roles


def _resources() -> list[tuple[str, str, str]]:
    """Every resource in the bootstrap root: (type, name, body without comments)."""
    out = []
    for tf in sorted(ROOT.glob("*.tf")):
        for kind, name, body in RESOURCE.findall(tf.read_text()):
            out.append((kind, name, "\n".join(line.split("#")[0] for line in body.splitlines())))
    return out


def test_every_custom_role_holds_exactly_its_permissions():
    assert _roles() == {
        "tfPlanBucketReader": ["storage.buckets.get"],
        "tfApplyBucketAdmin": ["storage.buckets.get", "storage.buckets.getIamPolicy", "storage.buckets.setIamPolicy",
                               "storage.buckets.update"],
        "tfApplyServiceAccounts": ["iam.serviceAccounts.create", "iam.serviceAccounts.get", "iam.serviceAccounts.list",
                                   "iam.serviceAccounts.update"],
        "tfApplyRepository": sorted(REPOSITORY_READ + REPOSITORY_SETTINGS),
        "tfApplyPlanObject": ["storage.objects.delete", "storage.objects.get"],
        "tfBootstrapResourceIam": ["artifactregistry.repositories.getIamPolicy",
                                   "artifactregistry.repositories.setIamPolicy", "storage.buckets.getIamPolicy",
                                   "storage.buckets.setIamPolicy"],
        "tfApplySecrets": ["secretmanager.secrets.create", "secretmanager.secrets.get",
                           "secretmanager.secrets.getIamPolicy", "secretmanager.secrets.list",
                           "secretmanager.secrets.setIamPolicy", "secretmanager.secrets.update"],
        "tfApplyLogExclusions": ["logging.exclusions.create", "logging.exclusions.get", "logging.exclusions.list",
                                 "logging.exclusions.update", "logging.notificationRules.create",
                                 "logging.notificationRules.get", "logging.notificationRules.list",
                                 "logging.notificationRules.update"],
        "tfPlanLogExclusions": ["logging.exclusions.get", "logging.exclusions.list"],
        "tfPlanBudgetReader": ["billing.resourcebudgets.read", "resourcemanager.projects.get"],
        "tfApplyCloudSql": CLOUD_SQL_APPLY,
        "tfPlanCloudSql": CLOUD_SQL_PLAN,
    }  # fmt: skip


def test_only_the_apply_account_writes_logging_notification_rules_and_never_deletes_one():
    """A log-based alert policy (condition_matched_log) creates a Logging notification rule underneath: CreateAlertPolicy
    failed for the apply account with `logging.notificationRules.create` denied. It holds create, get, list and update
    in `tfApplyLogExclusions`, and no delete (the guard refuses deletes). The plan account reads alert policies through
    roles/monitoring.viewer and needs no notification-rule permission."""
    held = {
        rid: [p for p in perms if p.startswith("logging.notificationRules.")]
        for rid, perms in _roles().items()
    }
    assert {rid: perms for rid, perms in held.items() if perms} == {
        "tfApplyLogExclusions": ["logging.notificationRules.create", "logging.notificationRules.get",
                                 "logging.notificationRules.list", "logging.notificationRules.update"],
    }  # fmt: skip
    granted = {p for perms in _roles().values() for p in perms}
    assert "logging.notificationRules.delete" not in granted and "logging.notificationRules.*" not in granted


def test_no_custom_role_holds_an_artifact_registry_permission_outside_the_allowlist():
    allowed = set(REPOSITORY_READ + REPOSITORY_SETTINGS)
    held = {p for perms in _roles().values() for p in perms if p.startswith("artifactregistry.")}
    assert held <= allowed, sorted(held - allowed)


def test_no_project_level_grant_of_an_artifact_registry_role_or_the_repository_role():
    """Project-wide, the repository role would reach every repository: not in tf_apply, tf_apply_custom or any other."""
    project = [(name, body) for kind, name, body in _resources() if kind == "google_project_iam_member"]
    assert {name for name, _ in project} >= {"tf_plan", "tf_plan_custom", "tf_apply", "tf_apply_custom"}
    for name, body in project:
        assert "artifactregistry" not in body, name
        assert "tf_repository" not in body, name


def test_each_account_has_exactly_one_artifact_registry_grant_on_the_one_repository():
    """Any other Artifact Registry role (writer, repoAdmin, admin) to the plan or apply account, at any scope, fails."""
    registry = []
    for kind, name, body in _resources():
        is_iam = re.search(r"_iam_(member|binding|policy)$", kind)
        if kind.startswith("google_artifact_registry") or (
            is_iam and re.search(r"artifactregistry|tf_repository", body)
        ):
            registry.append((kind, name, body))
    assert [(kind, name) for kind, name, _ in registry] == [
        ("google_artifact_registry_repository_iam_member", "tf_plan"),
        ("google_artifact_registry_repository_iam_member", "tf_apply"),
    ]
    plan, apply = (body for _, _, body in registry)
    for body in (plan, apply):
        assert "repository = local.image_repository" in body
    assert 'role       = "roles/artifactregistry.reader"' in plan and "member     = local.plan_member" in plan
    assert 'role       = "projects/${var.project_id}/roles/tfApplyRepository"' in apply
    assert "member     = local.apply_member" in apply
    # The repository role is bound nowhere else.
    code = "".join(tf.read_text() for tf in ROOT.glob("*.tf"))
    assert code.count("roles/tfApplyRepository") == 1


def _resource(kind: str, name: str) -> str:
    found = [body for k, n, body in _resources() if (k, n) == (kind, name)]
    assert len(found) == 1, (kind, name)
    return found[0]


def _main_code() -> str:
    """The main root and its child modules (modules/: the admin control plane), comments stripped."""
    files = sorted(MAIN.glob("*.tf")) + sorted(MAIN.glob("modules/**/*.tf"))
    return "\n".join(line.split("#", 1)[0] for tf in files for line in tf.read_text().splitlines())


def test_the_cloud_sql_roles_are_bound_once_each_to_their_account():
    plan = _resource("google_project_iam_member", "tf_plan_custom")
    apply = _resource("google_project_iam_member", "tf_apply_custom")
    assert 'cloud_sql      = "projects/${var.project_id}/roles/tfPlanCloudSql"' in plan
    assert 'cloud_sql        = "projects/${var.project_id}/roles/tfApplyCloudSql"' in apply
    code = "".join(tf.read_text() for tf in ROOT.glob("*.tf"))
    assert code.count("roles/tfApplyCloudSql") == 1
    assert code.count("roles/tfPlanCloudSql") == 1


def test_the_apply_account_needs_no_cloud_sql_instance_create_while_main_has_one_instance():
    """instances.create stays out while the main root's one instance exists; a second instance is a bootstrap change."""
    assert len(re.findall(r'^resource "google_sql_database_instance"', _main_code(), re.M)) == 1
    assert "cloudsql.instances.create" not in {p for perms in _roles().values() for p in perms}


def test_the_admin_buckets_are_the_main_roots_and_each_account_has_one_grant_on_each():
    """The bucket names are the main root's (admin.tf, admin_control.tf); the plan account reads their settings
    (tfPlanBucketReader), the apply account their settings and IAM (tfApplyBucketAdmin), at bucket level only."""
    code = IAM.read_text()
    names = dict(re.findall(r'^\s+(state|snapshots)\s+=\s+"([^"]+)"', code, re.M))
    assert names == {
        "state": "${var.project_id}-admin-state",
        "snapshots": "${var.project_id}-admin-snapshots",
    }
    main = _main_code()
    for name in names.values():
        assert f'name                        = "{name}"' in main, name
    plan = _resource("google_storage_bucket_iam_member", "tf_plan_admin_buckets")
    apply = _resource("google_storage_bucket_iam_member", "tf_apply_admin_buckets")
    for body, role, member in (
        (plan, '"projects/${var.project_id}/roles/tfPlanBucketReader"', "local.plan_member"),
        (apply, '"projects/${var.project_id}/roles/tfApplyBucketAdmin"', "local.apply_member"),
    ):
        assert "for_each = local.admin_buckets" in body and "bucket   = each.value" in body
        assert f"role     = {role}" in body and f"member   = {member}" in body


def test_no_bucket_create_while_the_main_root_creates_no_new_bucket():
    """Every bucket the main root declares exists (the staging bucket, and the admin's two from the last shell apply),
    so the apply account holds no storage.buckets.create. A new bucket in the main root is a bootstrap change."""
    buckets = set(re.findall(r'^resource "google_storage_bucket" "(\w+)"', _main_code(), re.M))
    assert buckets == {"ingest_staging", "admin_state", "admin_snapshots"}
    assert "storage.buckets.create" not in {p for perms in _roles().values() for p in perms}


def test_the_apply_account_acts_as_the_admin_account_the_main_root_makes():
    """Genesis's grant (only genesis sets IAM on a service account)."""
    code = GENESIS_IAM.read_text()
    assert 'admin            = "${var.service}-admin-run"' in code
    assert 'account_id   = "${var.service}-admin-run"' in _main_code()
    body = re.search(
        r'resource "google_service_account_iam_member" "tf_apply_acts_as" \{(.*?)^\}', code, re.S | re.M
    )
    assert (
        'for_each           = toset(["runtime", "ingest", "ingest_scheduler", "usage", "admin"])'
        in body.group(1)
    )
    assert 'role               = "roles/iam.serviceAccountUser"' in body.group(1)
    assert "member             = local.apply_member" in body.group(1)


def test_the_admins_cloud_sql_grants_are_what_admin_control_tf_promises():
    """admin_control.tf: connect (cloudsql.client) and log in as its IAM user (cloudsql.instanceUser), project grants
    conditioned on the admin's instance, here under google_project_iam_member.admin_sql. Cloud SQL's IAM Conditions
    page gives the condition's form (resource.name of the instance and resource.service)."""
    body = _resource("google_project_iam_member", "admin_sql")
    assert (
        'for_each = { client = "roles/cloudsql.client", instance_user = "roles/cloudsql.instanceUser" }'
        in body
    )
    assert (
        'member   = "serviceAccount:${var.service}-admin-run@${var.project_id}.iam.gserviceaccount.com"'
        in body
    )
    assert (
        "expression  = \"resource.name == '${local.admin_instance}' && resource.service == 'sqladmin.googleapis.com'\""
        in body
    )
    assert 'admin_instance = "projects/${var.project_id}/instances/${var.service}-admin"' in IAM.read_text()
    assert (
        'name                = "${var.service}-admin"' in _main_code()
    )  # the instance's name in admin_control.tf
    # The two Cloud SQL roles appear nowhere else, and neither account holds a predefined Cloud SQL role.
    code = "\n".join(b for _, _, b in _resources())
    assert set(re.findall(r'"(roles/cloudsql\.\w+)"', code)) == {
        "roles/cloudsql.client",
        "roles/cloudsql.instanceUser",
    }


# Never in this root: project or role IAM administration, workload identity administration, service-account IAM
# beyond actAs on the main root's runtime accounts, and what #198 added for types the main root doesn't have.
NEVER_ROLES = {
    "roles/owner", "roles/editor", "roles/viewer",
    "roles/resourcemanager.projectIamAdmin", "roles/iam.securityAdmin", "roles/iam.roleAdmin",
    "roles/iam.organizationRoleAdmin", "roles/iam.workloadIdentityPoolAdmin", "roles/iam.serviceAccountAdmin",
    "roles/iam.serviceAccountKeyAdmin", "roles/iam.serviceAccountTokenCreator", "roles/storage.admin",
    "roles/cloudsql.admin", "roles/cloudsql.editor", "roles/cloudsql.viewer", "roles/artifactregistry.admin",
    "roles/logging.configWriter", "roles/monitoring.editor", "roles/monitoring.admin",
}  # fmt: skip
NEVER_PERMISSION_PREFIXES = (
    "resourcemanager.projects.setIamPolicy",
    "iam.roles.",
    "iam.workloadIdentityPool",
    "iam.serviceAccounts.setIamPolicy",
    "iam.serviceAccounts.delete",
    "iam.serviceAccountKeys.",
    "storage.buckets.create",
    "storage.buckets.delete",
    "cloudsql.instances.create",
    "cloudsql.instances.delete",
    "cloudsql.instances.login",
    "cloudsql.instances.connect",
    "cloudsql.instances.executeSql",
    "cloudsql.instances.export",
    "cloudsql.instances.import",
    "cloudsql.instances.clone",
    "cloudsql.backupRuns.",
    "cloudsql.databases.delete",
    "cloudsql.users.delete",
    "secretmanager.versions.",
    # #198's future types: none is in the main root.
    "monitoring.dashboards.",
    "monitoring.groups.",
    "monitoring.services.",
    "monitoring.slos.",
    "monitoring.snoozes.",
    "artifactregistry.repositories.create",
    "logging.logMetrics.",
    "logging.sinks.",
)


def test_the_never_list():
    # Every custom role (all genesis's): the pipeline's, and tfBootstrapResourceIam (IAM on the repository and three
    # buckets, for the bootstrap apply account only; tests/test_genesis.py checks its boundary).
    roles = _roles()
    held = sorted(p for perms in roles.values() for p in perms if p.startswith(NEVER_PERMISSION_PREFIXES))
    assert held == []
    assert not [p for perms in roles.values() for p in perms if "*" in p]
    # the one delete: tfApplyPlanObject's, on a saved plan once applied
    assert {p for perms in roles.values() for p in perms if p.endswith(".delete")} == {
        "storage.objects.delete"
    }
    assert [r for r, perms in roles.items() if "storage.objects.delete" in perms] == ["tfApplyPlanObject"]
    code = "\n".join(b for _, _, b in _resources())
    assert not set(re.findall(r'"(roles/[\w.]+)"', code)) & NEVER_ROLES
    # Service-account IAM: none in the bootstrap (the sign-in and actAs grants are genesis's).
    assert not [n for k, n, _ in _resources() if k.startswith("google_service_account_iam")]
    assert not [n for k, n, _ in _resources() if k == "google_project_iam_custom_role"]
    # Bucket grants name their bucket (no project-wide bucket role conditioned on a name prefix, as #198 had).
    buckets = {
        re.search(r"^\s*bucket\s*=\s*(\S+)", b, re.M).group(1)
        for k, _, b in _resources()
        if k == "google_storage_bucket_iam_member"
    }
    assert buckets == {
        "local.staging_bucket",
        "each.value",
    }  # the state and plans buckets' grants are genesis's
    assert not [b for k, _, b in _resources() if k == "google_project_iam_member" and "storage" in b]
    # Project IAM: the plan and apply accounts' roles, and the admin's two Cloud SQL grants; nothing else.
    project = sorted(
        n
        for k, n, _ in _resources()
        if k.startswith("google_project_iam_") and k != "google_project_iam_custom_role"
    )
    assert project == [
        "admin_sql",
        "tf_apply",
        "tf_apply_custom",
        "tf_plan",
        "tf_plan_budget",
        "tf_plan_custom",
    ]
    assert not [
        k for k, _, _ in _resources() if k in {"google_project_iam_binding", "google_project_iam_policy"}
    ]
