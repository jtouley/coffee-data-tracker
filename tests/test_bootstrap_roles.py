"""The bootstrap's custom roles hold exactly these permissions: a change to one is a change to what GitHub's plan or
apply account may do, so it shows up here and in review, not only in a plan.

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


def _roles() -> dict[str, list[str]]:
    code = IAM.read_text()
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
        "tfApplySecrets": ["secretmanager.secrets.create", "secretmanager.secrets.get",
                           "secretmanager.secrets.getIamPolicy", "secretmanager.secrets.list",
                           "secretmanager.secrets.setIamPolicy", "secretmanager.secrets.update"],
        "tfApplyLogExclusions": ["logging.exclusions.create", "logging.exclusions.get", "logging.exclusions.list",
                                 "logging.exclusions.update", "logging.notificationRules.create",
                                 "logging.notificationRules.get", "logging.notificationRules.list",
                                 "logging.notificationRules.update"],
        "tfPlanLogExclusions": ["logging.exclusions.get", "logging.exclusions.list"],
        "tfPlanBudgetReader": ["billing.resourcebudgets.read", "resourcemanager.projects.get"],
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
    names = {"tf_plan", "tf_plan_custom", "tf_apply", "tf_apply_custom", "agent"}
    assert {name for name, _ in project} >= names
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
        ("google_artifact_registry_repository_iam_member", "agent"),
    ]
    plan, apply, agent = (body for _, _, body in registry)
    for body in (plan, apply, agent):
        assert "repository = local.image_repository" in body
    assert 'role       = "roles/artifactregistry.reader"' in plan and "member     = local.plan_member" in plan
    assert (
        'role       = "roles/artifactregistry.reader"' in agent and "member     = local.agent_member" in agent
    )
    assert "role       = google_project_iam_custom_role.tf_repository.id" in apply
    assert "member     = local.apply_member" in apply
    # The repository role is bound nowhere else.
    code = "".join(tf.read_text() for tf in ROOT.glob("*.tf"))
    assert code.count("google_project_iam_custom_role.tf_repository") == 1


# --- The agent sessions' account: read only, and nothing that acts as another account -------------------------------

AGENT_PROJECT_ROLES = [
    "roles/cloudbuild.builds.viewer",
    "roles/cloudscheduler.viewer",
    "roles/logging.viewer",
    "roles/run.viewer",
]


def test_the_agent_account_is_declared_like_the_others():
    main = (ROOT / "main.tf").read_text()
    m = re.search(r'^resource "google_service_account" "agent" \{\n(.*?)^\}', main, re.M | re.S)
    assert m and 'account_id   = "${var.service}-agent"' in m.group(1)
    assert "google_service_account.agent.email" in (ROOT / "outputs.tf").read_text()


def test_the_agent_holds_exactly_its_read_only_roles():
    """Not roles/viewer: Cloud Storage's convenience values give a project Viewer object reads on uniform-access
    buckets (the state, the saved plans, raw ingestion data). Every grant naming the agent is one of these."""
    agent = [(kind, name, body) for kind, name, body in _resources() if "local.agent_member" in body]
    assert sorted((kind, name) for kind, name, _ in agent) == [
        ("google_artifact_registry_repository_iam_member", "agent"),
        ("google_project_iam_member", "agent"),
    ]
    project = next(body for kind, _, body in agent if kind == "google_project_iam_member")
    assert sorted(re.findall(r'"(roles/[^"]+)"', project)) == AGENT_PROJECT_ROLES
    granted = " ".join(body for _, _, body in agent)
    for word in (
        "admin",
        "editor",
        "writer",
        "owner",
        "roles/viewer",
        "tokenCreator",
        "serviceAccountUser",
        "custom",
    ):
        assert word not in granted, word


def test_no_standing_impersonation_of_any_account_in_the_bootstrap():
    """Token creator, user (actAs) or workload identity on an account, to the agent: never in Terraform. A break-glass
    is the owner's time-bound grant, made by hand (docs/app/RUNNING.md, "Agent access")."""
    for kind, name, body in _resources():
        if kind.startswith("google_service_account_iam_"):
            assert "agent" not in body, name
        assert "serviceAccountTokenCreator" not in body, name
        assert kind != "google_service_account_key", name


def test_the_break_glass_override_is_refused_to_an_agent():
    """The override is the owner's, typed at a terminal: the script refuses it when the answers come from ANSWERS or
    the run impersonates an account (an agent's break-glass), before it reads the line."""
    code = (ROOT.parents[2] / "scripts/tf_break_glass.sh").read_text()
    branch = code[code.index('if [ "$rc" = 1 ]; then') :]
    refusal = branch.index('[ -z "${ANSWERS:-}" ] && [ -z "${GOOGLE_IMPERSONATE_SERVICE_ACCOUNT:-}" ] ||')
    assert refusal < branch.index("read -r -u 3 line")
    assert branch[refusal:].splitlines()[1].strip().startswith("die ")
