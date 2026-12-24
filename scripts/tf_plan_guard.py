#!/usr/bin/env python3
"""Guards and a scrubbed change list for a Terraform plan, read from `terraform show -json <planfile>`.

The guards start from the owner's cutover script's jq checks and widen them from exact addresses to resource types
and what is attached to Shopify's path, so a moved, renamed, indexed or module-wrapped resource can't slip past.
CI (terraform-plan.yml, and the apply workflow) and the owner's shell run the same file.

    python3 -I scripts/tf_plan_guard.py check  PLAN.json   # exit 0 pass, 1 a guard failed, 2 unreadable input
    python3 -I scripts/tf_plan_guard.py render PLAN.json   # Markdown: guard verdicts, changes, totals; exit 2 if
                                                            # it can't be scrubbed (nothing is printed then)
    python3 -I scripts/tf_plan_guard.py errors STEP LOG    # a failed Terraform step's log, reduced to a fixed
                                                            # message, file:line and checked addresses; exit 0
    python3 -I scripts/tf_plan_guard.py check  --root bootstrap PLAN.json   # the bootstrap root's guards instead
    python3 -I scripts/tf_plan_guard.py render --root bootstrap PLAN.json   # (src/terraform/bootstrap)
    python3 -I scripts/tf_plan_guard.py errors --root bootstrap STEP LOG    # the same, with the bootstrap's
                                                            # role-keyed addresses (["roles/browser"]) shown
    python3 -I scripts/tf_plan_guard.py expect EXPECTED.txt PLAN.json       # the plan's change set is within
                                                            # EXPECTED's lines (the genesis root); exit 0 or 1
    python3 -I scripts/tf_plan_guard.py material PLAN.json # prints `material`, or `revision-only: <a note naming
                                                            # the services>` when the plan's one difference is the
                                                            # revision name a deploy set; exit 0, or 2 if unreadable
    render --material-note PLAN.json                        # render, plus that note on a revision-only plan

`-` reads the JSON from stdin. Standard library only, so no install step is needed.

The plan JSON holds every variable in clear, sensitive or not, and Terraform's own messages can quote values. This
repository is public, so nothing here prints a value: output is fixed text, guard names, file:line, resource
addresses that pass Terraform's address syntax with plain keys, and the attribute paths that change (lower-case
names; a map key that looks like one, such as a label's, can appear). None may contain a variable value, egress IP
or TF_VAR_* environment value (compared case-folded, with separators removed). Anything else is refused.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

PASS, FAIL, UNREADABLE = 0, 1, 2

ACTIONS = {"no-op", "create", "read", "update", "delete", "forget"}
# Shopify's subnet, IP and NAT: their addresses (cutover script, "SHOP") and their names in GCP.
SHOPIFY_ADDRESS = re.compile(r"shopify_egress")
SHOPIFY_NAME = "shopify-egress"
NETWORK_TYPES = {"google_compute_network", "google_compute_router"}
# An allow-list: the only types that may change while attached to the ingest network or router. Anything else there
# (a route, firewall rule or policy, peering, router peer or interface, VPN tunnel, connector...) could take Shopify's
# egress off its NAT, so it is refused, as is a compute resource whose network or router is unknown at plan.
ON_INGEST_ALLOWED = {"google_compute_subnetwork", "google_compute_router_nat", "google_cloud_run_v2_job"}
NAT_TYPE = "google_compute_router_nat"
# The NAT's attributes that decide which IPs and subnets it serves; everything else (ports, logging) may change.
NAT_PINNED = (
    "router",
    "nat_ips",
    "nat_ip_allocate_option",
    "source_subnetwork_ip_ranges_to_nat",
    "subnetwork",
)
JOB_TYPE = "google_cloud_run_v2_job"
SHOPIFY_JOBS = ("crawl-shopify", "crawl-retry")
WIF_TYPE_PREFIX = "google_iam_workload_identity_pool"  # pools, providers, and IAM on them
WIF_MARKERS = ("workloadidentitypools", "principalset:", "principal:")
WIF_ROLES = {"roles/iam.workloadIdentityUser", "roles/iam.workloadIdentityPoolAdmin"}
DIGEST = "@sha256:[0-9a-f]{64}"
# The accounts whose trust the pipeline must never change: the deploy account (deploy.tf) and the plan and apply
# accounts (src/terraform/bootstrap). Their resources, IAM on them, and any grant to them are the owner's, by hand.
GUARDED_ACCOUNTS = (
    "registry-coffee-deploy",
    "registry-coffee-tf-plan",
    "registry-coffee-tf-apply",
    "registry-coffee-tf-boot-plan",  # the bootstrap's plan and apply accounts (src/terraform/genesis)
    "registry-coffee-tf-boot",
)
SA_TYPE = "google_service_account"
SA_KEY_TYPE = "google_service_account_key"  # sign-in is Workload Identity Federation: no key, for any account
DEPLOY_ACCOUNT = "registry-coffee-deploy"
# The deploy account's own grants (deploy.tf), exactly: its registry writer and service developer roles.
DEPLOY_GRANTS = {
    ("google_artifact_registry_repository_iam_member", "roles/artifactregistry.writer"),
    ("google_cloud_run_v2_service_iam_member", "roles/run.developer"),
}
CUSTOM_ROLE_TYPES = ("google_project_iam_custom_role", "google_organization_iam_custom_role")
# Roles that let their holder act as, or make keys for, service accounts: refused anywhere they'd be granted.
IMPERSONATION_ROLES = {
    "roles/iam.serviceAccountTokenCreator",
    "roles/iam.serviceAccountUser",
    "roles/iam.serviceAccountKeyAdmin",
    "roles/iam.serviceAccountAdmin",
    "roles/iam.serviceAccountOpenIdTokenCreator",
    "roles/iam.roleAdmin",
    "roles/iam.securityAdmin",
    "roles/resourcemanager.projectIamAdmin",
    "roles/owner",
    "roles/editor",
}
# (roles/iam.workloadIdentityUser is the workload-identity guard's.)
# The only resources a plan may forget (`removed { lifecycle { destroy = false } }`): the admin's control plane at
# its root addresses before src/terraform/modules/admin_control, which GitHub's plan and apply accounts can't read
# (admin_control.tf says why). A forget leaves the object in GCP and edits the state only. Exactly ["forget"], at
# these root addresses (any instance key): a forget of anything else, a delete, or a forget with any other action
# is refused, as before. tests/test_admin_terraform.py checks this list is admin_control.tf's removed blocks.
FORGET_ALLOWED = frozenset(
    {
        "google_sql_database_instance.admin",
        "google_sql_database.admin",
        "google_sql_user.admin",
        "google_storage_bucket.admin_state",
        "google_storage_bucket_iam_member.admin_state",
        "google_storage_bucket.admin_snapshots",
        "google_storage_bucket_iam_member.admin_snapshots",
        "google_storage_bucket_iam_member.ingest_snapshots",
    }
)
_INSTANCE_KEY = re.compile(r'\[(?:[0-9]+|"[A-Za-z0-9_.-]+")\]$')
NUMERIC_ACCOUNT = re.compile(r"serviceaccounts/[0-9]+$")

# Terraform's address syntax, with for_each keys limited to plain characters (no quotes, spaces, @, /, backticks).
_KEY = r'(?:\[(?:[0-9]+|"[A-Za-z0-9_.-]+")\])?'
ADDRESS = re.compile(
    rf"(?:module\.[A-Za-z_][A-Za-z0-9_-]*{_KEY}\.)*(?:data\.)?[a-z0-9_]+\.[A-Za-z_][A-Za-z0-9_-]*{_KEY}"
)
# The bootstrap root keys its grants by role ("roles/browser"): a slash, and nothing else, is also allowed there.
_ROLE_KEY = r'(?:\[(?:[0-9]+|"[A-Za-z0-9_./-]+")\])?'
BOOTSTRAP_ADDRESS = re.compile(rf"[a-z0-9_]+\.[A-Za-z_][A-Za-z0-9_-]*{_ROLE_KEY}")
ATTRIBUTE = re.compile(r"[a-z][a-z0-9_]{0,40}")
FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.tf(?:vars)?")
STEPS = ("fmt", "init", "validate", "plan", "show", "apply")
MIN_SCRUB_LEN = 6  # shorter strings would match addresses by accident; compared after normalize()


class Unreadable(Exception):
    """The input isn't a plan we can judge, or can't be printed safely: every caller fails closed on it.

    Every message is fixed text: it never quotes the plan."""


def jq(value, *path):
    """jq's `.a.b[0]` semantics: a missing key, an index past the end, or null along the way gives None.

    Indexing the wrong type (a key into a list, an index into a string) is an error in jq, and the cutover script
    stopped on it (set -e); here it raises Unreadable, so the guard fails closed the same way.
    """
    for step in path:
        if value is None:
            return None
        if not isinstance(value, list if isinstance(step, int) else dict):
            raise Unreadable("a resource change has a shape the guard doesn't understand")
        if isinstance(step, int):
            value = value[step] if -len(value) <= step < len(value) else None
        else:
            value = value.get(step)
    return value


def jq_equal(a, b) -> bool:
    """jq's `==`: numbers by value, booleans never equal to numbers, objects key by key."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(jq_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(jq_equal(x, y) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b


def normalize(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.casefold())


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


class Scrubber:
    """The one gate every printed address goes through."""

    def __init__(self, private: Iterable[str], syntax: re.Pattern = ADDRESS):
        self.private = {n for n in map(normalize, private) if len(n) >= MIN_SCRUB_LEN}
        self.syntax = syntax

    def printable(self, address: str) -> str:
        if not isinstance(address, str) or not self.syntax.fullmatch(address):
            raise Unreadable("an address is outside Terraform's address syntax with plain keys")
        n = normalize(address)
        if any(p in n for p in self.private):
            raise Unreadable("an address contains a value from the plan")
        return address

    def attribute(self, path: str) -> str | None:
        """An attribute path such as `template.containers.image`, or None if it can't be shown: every segment a
        schema-style name (map keys that are data, such as labels or env names, rarely are), and no private value."""
        if not all(ATTRIBUTE.fullmatch(seg) for seg in path.split(".")):
            return None
        n = normalize(path)
        return None if any(p in n for p in self.private) else path


@dataclass
class Plan:
    changes: list[dict]
    variables: dict
    raw: dict = field(repr=False)

    def var(self, name: str):
        return jq(self.variables, name, "value")

    def scrubber(self, root: str = "main") -> Scrubber:
        found = _strings({k: jq(v, "value") for k, v in self.variables.items() if isinstance(v, dict)})
        for source in (jq(self.raw, "planned_values", "outputs"), jq(self.raw, "output_changes")):
            if isinstance(source, dict):
                # the values only: an output's `actions` or `type` ("create", "string") would match addresses
                found += _strings(
                    [
                        [jq(v, f) for f in ("value", "before", "after")]
                        for k, v in source.items()
                        if k.endswith("egress_ip") and isinstance(v, dict)
                    ]
                )
        return Scrubber(found, BOOTSTRAP_ADDRESS if root == "bootstrap" else ADDRESS)


def load(text: str) -> Plan:
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise Unreadable("not JSON") from e
    if not isinstance(doc, dict):
        raise Unreadable("not `terraform show -json` output")
    version = doc.get("format_version")
    if not isinstance(version, str) or version.split(".")[0] != "1":
        raise Unreadable("not `terraform show -json` output in format 1.x")
    if doc.get("errored") is True or doc.get("complete") is False:
        raise Unreadable("the plan errored or is incomplete")
    changes, variables = doc.get("resource_changes"), doc.get("variables")
    if not isinstance(changes, list) or not isinstance(variables, dict):
        raise Unreadable("resource_changes or variables is missing or has the wrong shape")
    for rc in changes:
        if not isinstance(rc, dict) or not all(isinstance(rc.get(k), str) for k in ("address", "type")):
            raise Unreadable("a resource change has no address or type")
        if not isinstance(rc.get("previous_address", ""), str) or not isinstance(rc.get("change"), dict):
            raise Unreadable("a resource change has the wrong shape")
        acts = rc["change"].get("actions")
        if (
            not isinstance(acts, list)
            or not acts
            or not all(isinstance(a, str) for a in acts)
            or not set(acts) <= ACTIONS
        ):
            raise Unreadable("a resource change has no actions, or one the guard doesn't know")
    return Plan(changes=changes, variables=variables, raw=doc)


def actions(rc: dict) -> list[str]:
    return rc["change"]["actions"]


def is_change(rc: dict) -> bool:
    return actions(rc) not in (["no-op"], ["read"])


def importing(rc: dict) -> bool:
    return jq(rc, "change", "importing") is not None


def moved(rc: dict) -> bool:
    return bool(rc.get("previous_address")) and rc.get("previous_address") != rc["address"]


def touched(rc: dict) -> bool:
    """A change, an import or a move: anything the approver should see."""
    return is_change(rc) or importing(rc) or moved(rc)


def addresses(rc: dict) -> list[str]:
    return [a for a in (rc["address"], rc.get("previous_address")) if a]


def unknown(rc: dict, *path) -> bool:
    """after_unknown marks a value Terraform learns only at apply: `true` at the path or at any parent of it."""
    value = jq(rc, "change", "after_unknown")
    for step in path:
        if value is True:
            return True
        if not isinstance(value, list if isinstance(step, int) else dict):
            return False
        value = jq(value, step)
    return value is True


# --- The guards: each returns the addresses that break it (empty = pass). -----------------------------------------


def allowed_forget(rc: dict) -> bool:
    """A forget the guard allows: exactly ["forget"], of a managed resource at a FORGET_ALLOWED root address, that was
    at that address before this plan. Terraform plans a `moved` into a removed block's address as one forget at the
    new address, with `previous_address` naming the old one, so a forget moved in from anywhere else is refused:
    otherwise any root bucket, bucket grant or Cloud SQL resource could be dropped from the state through the list."""
    base = _INSTANCE_KEY.sub("", rc["address"])
    return (
        actions(rc) == ["forget"]
        and not moved(rc)
        and rc.get("mode", "managed") == "managed"
        and not rc.get("module_address")
        and base in FORGET_ALLOWED
        and base == f"{rc['type']}.{rc.get('name', '')}"
    )


def no_delete_or_replace(plan: Plan) -> list[str]:
    """Never destroy, replace or stop managing anything: no action is `delete` or `forget`, except a forget of a
    FORGET_ALLOWED address."""
    return [
        rc["address"]
        for rc in plan.changes
        if {"delete", "forget"} & set(actions(rc)) and not allowed_forget(rc)
    ]


def _nat_subnet_names(nat) -> list[str]:
    subnets = jq(nat, "subnetwork")
    if subnets is None:
        return []
    if not isinstance(subnets, list):
        raise Unreadable("a NAT's subnetwork list has a shape the guard doesn't understand")
    # a subnet whose name is unknown (null at plan) might be Shopify's: count it as Shopify's, so the NAT is protected
    return [n if isinstance(n, str) else SHOPIFY_NAME for n in (jq(s, "name") for s in subnets)]


def _shopify_nat(rc: dict) -> bool:
    before, after = jq(rc, "change", "before"), jq(rc, "change", "after")
    names = [jq(before, "name"), jq(after, "name")] + _nat_subnet_names(before) + _nat_subnet_names(after)
    return any(SHOPIFY_ADDRESS.search(a) for a in addresses(rc)) or any(
        isinstance(n, str) and SHOPIFY_NAME in n for n in names
    )


ATTACHMENT_FIELDS = {"network", "router", "peer_network", "attachment_target", "network_url"}


def _attachments(value) -> list[str]:
    """The strings under attachment fields (network, router...), at any depth: what a resource is attached to."""
    if isinstance(value, list):
        return [s for v in value for s in _attachments(v)]
    if isinstance(value, dict):
        return [
            s for k, v in value.items() for s in (_strings(v) if k in ATTACHMENT_FIELDS else _attachments(v))
        ]
    return []


def shopify_network_path(plan: Plan) -> list[str]:
    """Shopify's path stays as it is: no change to any network or router; on the ingest network or router, changes
    only to the allowed types (ON_INGEST_ALLOWED); no new NAT on the ingest router; a NAT
    that serves Shopify's subnet (by address, name or subnet, before or after) changes only its port and logging
    settings; and nothing else named for Shopify's egress (its subnet, its IP) changes."""
    service = plan.var("service")
    if not isinstance(service, str) or not service:
        raise Unreadable("var.service is missing from the plan")
    router = f"{service}-ingest"
    bad = []
    for rc in plan.changes:
        if not is_change(rc):
            continue
        before, after = jq(rc, "change", "before"), jq(rc, "change", "after")
        if rc["type"] in NETWORK_TYPES:
            bad.append(rc["address"])
        elif rc["type"] not in ON_INGEST_ALLOWED and (
            any(
                t == router or t.endswith((f"/networks/{router}", f"/routers/{router}"))
                for t in _attachments([before, after])
            )
            or (
                rc["type"].startswith("google_compute_")
                and any(unknown(rc, k) for k in ("network", "router"))
            )
        ):
            bad.append(
                rc["address"]
            )  # attached to the ingest network or router (by name, id or link), or unknown
        elif rc["type"] == NAT_TYPE:
            # a new NAT on the ingest router, or on a router not known until apply
            if "create" in actions(rc) and (jq(after, "router") in (router, None) or unknown(rc, "router")):
                bad.append(rc["address"])
            elif (unknown(rc, "subnetwork") or _shopify_nat(rc)) and not all(
                jq_equal(jq(before, k), jq(after, k)) for k in NAT_PINNED
            ):
                bad.append(rc["address"])  # a NAT serving Shopify's subnet changes more than its ports
        elif any(SHOPIFY_ADDRESS.search(a) for a in addresses(rc)) or any(
            isinstance(n, str) and SHOPIFY_NAME in n for n in (jq(before, "name"), jq(after, "name"))
        ):
            bad.append(rc["address"])
    return bad


def shopify_jobs_network(plan: Plan) -> list[str]:
    """crawl-shopify and crawl-retry keep their network (vpc_access) as it is."""
    bad = []
    path = ("template", 0, "template", 0, "vpc_access")
    for rc in plan.changes:
        if rc["type"] != JOB_TYPE or jq(rc, "change", "before", "name") not in SHOPIFY_JOBS:
            continue
        if not jq_equal(jq(rc, "change", "before", *path), jq(rc, "change", "after", *path)):
            bad.append(rc["address"])
    return bad


def ingest_image_pinned(plan: Plan) -> list[str]:
    """The ingest image is the build's own repository, pinned by digest, and every job runs exactly that image (an
    image from another registry, or one only known at apply, fails)."""
    bad = []
    region, project, service = (plan.var(n) for n in ("region", "project_id", "service"))
    image = plan.var("ingest_image")
    if not all(isinstance(v, str) and v for v in (region, project, service)):
        bad.append("var.region")
    else:
        repo = re.escape(f"{region}-docker.pkg.dev/{project}/{service}/ingest")
        if not (isinstance(image, str) and re.fullmatch(repo + DIGEST, image)):
            bad.append("var.ingest_image")
    pinned = bad == []  # with no valid pin, every job's image fails too
    containers = ("template", 0, "template", 0, "containers")
    for rc in plan.changes:
        if rc["type"] != JOB_TYPE or actions(rc) == ["delete"]:
            continue
        listed = jq(rc, "change", "after", *containers)
        images = [jq(c, "image") for c in listed] if isinstance(listed, list) and listed else [None]
        # exactly var.ingest_image: a digest from another registry, or an image unknown at plan, fails
        if not (pinned and all(i == image for i in images)):
            bad.append(rc["address"])
    return bad


SERVICE_TYPE = "google_cloud_run_v2_service"
# cloud_run.tf creates the service with Google's sample image; deploys put the app's in.
SERVICE_PLACEHOLDER = "us-docker.pkg.dev/cloudrun/container/hello"


def app_image_pinned(plan: Plan) -> list[str]:
    """A Cloud Run service whose image Terraform would set (created, changed, or unknown at plan) gets the app's own
    repository, pinned by digest: the ingest image's rule. Deploys set the image outside Terraform (ignore_changes),
    so an unchanged image passes."""
    region, project, service = (plan.var(n) for n in ("region", "project_id", "service"))
    pinned = re.compile(re.escape(f"{region}-docker.pkg.dev/{project}/{service}/app") + DIGEST)
    containers = ("template", 0, "containers")
    bad = []
    for rc in plan.changes:
        if rc["type"] != SERVICE_TYPE or not is_change(rc) or actions(rc) == ["delete"]:
            continue
        before, after = jq(rc, "change", "before", *containers), jq(rc, "change", "after", *containers)
        images = [jq(c, "image") for c in after] if isinstance(after, list) and after else [None]
        old = [jq(c, "image") for c in before] if isinstance(before, list) else None
        if images == old and not unknown(rc, *containers):
            continue
        if actions(rc) == ["create"] and images == [SERVICE_PLACEHOLDER]:
            continue
        if not all(isinstance(i, str) and pinned.fullmatch(i) for i in images):
            bad.append(rc["address"])
    return bad


def workload_identity(plan: Plan) -> list[str]:
    """No change to a workload identity pool or provider, or to an IAM grant that names one (or grants the
    workload identity roles): the gate isn't managed by what it gates."""
    bad = []
    for rc in plan.changes:
        if not (is_change(rc) or importing(rc)):
            continue
        if rc["type"].startswith(WIF_TYPE_PREFIX):
            bad.append(rc["address"])
        elif "_iam_" in rc["type"]:
            sides = [jq(rc, "change", "before"), jq(rc, "change", "after")]
            text = [s.casefold() for s in _strings(sides)]
            roles = {jq(s, "role") for s in sides if s is not None}
            if any(m in s for s in text for m in WIF_MARKERS) or roles & WIF_ROLES or unknown(rc, "role"):
                bad.append(rc["address"])
    return bad


def _names(text: list[str], *accounts: str) -> bool:
    """An account named by email, bare id or resource path in any of these (case-folded) strings."""
    return any(f"{a}@" in s or s == a or s.endswith(f"/{a}") for s in text for a in accounts)


# Output-only attributes that record who created or last changed a Cloud Run job or service: the provider fills them
# from the caller, and no configuration can set them. After an apply they name the apply account itself, so reading
# them would refuse every later change to that job (#301: the build job, which #291's apply last changed). Dropped,
# at the resource's top level only, before the generic check below; every other attribute is still read.
OUTPUT_ONLY_IDENTITY = {
    "google_cloud_run_v2_job": ("creator", "last_modifier"),
    "google_cloud_run_v2_service": ("creator", "last_modifier"),
}


def _without_output_identity(rtype: str, side):
    drop = OUTPUT_ONLY_IDENTITY.get(rtype)
    if not drop or not isinstance(side, dict):
        return side
    return {k: v for k, v in side.items() if k not in drop}


def guarded_accounts(plan: Plan) -> list[str]:
    """No change to the deploy, plan or apply account itself, and no other resource naming the plan or apply account
    (Cloud Run jobs' and services' output-only creator and last_modifier excepted: OUTPUT_ONLY_IDENTITY);
    no service account key for any account; no custom role, created, changed or granted; no grant of a role that
    impersonates, makes keys or administers roles, on any resource, to anyone; no grant naming the plan or apply
    account; none naming the deploy account but its registry writer and service developer roles; no service account
    IAM naming its account by numeric id. In project and service account IAM, a role, account or policy unknown at
    plan fails closed, and so does an unknown member unless the plan creates (non-guarded) accounts it can be."""
    creates_accounts = any(rc["type"] == SA_TYPE and "create" in actions(rc) for rc in plan.changes)
    ci = [a for a in GUARDED_ACCOUNTS if a != DEPLOY_ACCOUNT]
    bad = []
    for rc in plan.changes:
        if not (is_change(rc) or importing(rc)):
            continue
        sides = [_without_output_identity(rc["type"], jq(rc, "change", side)) for side in ("before", "after")]
        strings = _strings(sides)
        text = [s.casefold() for s in strings]
        rtype = rc["type"]
        if rtype == SA_TYPE:
            refuse = _names(text, *GUARDED_ACCOUNTS) or unknown(rc, "account_id")
        elif rtype == SA_KEY_TYPE or rtype in CUSTOM_ROLE_TYPES:
            refuse = True
        elif "_iam_" in rtype:
            roles = {s for s in strings if s.startswith(("roles/", "projects/", "organizations/"))} | {
                r for s in text for r in IMPERSONATION_ROLES if r.casefold() in s
            }
            roles = {r for r in roles if "/roles/" in r or r.startswith("roles/")}
            sa_or_project = rtype.startswith(("google_service_account_iam_", "google_project_iam_"))
            refuse = (
                _names(text, *ci)
                or (_names(text, DEPLOY_ACCOUNT) and not {(rtype, r) for r in roles} <= DEPLOY_GRANTS)
                or bool(roles & IMPERSONATION_ROLES)
                or any(not r.startswith("roles/") for r in roles)
                or (
                    rtype.startswith("google_service_account_iam_")
                    and any(NUMERIC_ACCOUNT.search(s) for s in text)
                )
                or (
                    sa_or_project
                    and any(unknown(rc, k) for k in ("service_account_id", "policy_data", "role"))
                )
                or (
                    sa_or_project
                    and not creates_accounts
                    and any(unknown(rc, k) for k in ("member", "members"))
                )
            )
        else:
            refuse = _names(text, *ci)  # e.g. a job or schedule that would run as the plan or apply account
        if refuse:
            bad.append(rc["address"])
    return bad


GUARDS: list[tuple[str, str, Callable[[Plan], list[str]]]] = [
    (
        "no-delete-or-replace",
        "nothing is destroyed or replaced; nothing is forgotten but the admin control plane's allow-listed"
        " addresses, none moved in",
        no_delete_or_replace,
    ),
    (
        "shopify-network-path",
        "the network, the router and Shopify's NAT, subnet and IP: unchanged",
        shopify_network_path,
    ),
    ("shopify-jobs-network", "crawl-shopify and crawl-retry keep their network", shopify_jobs_network),
    ("ingest-image-pinned", "the ingest image is pinned by digest", ingest_image_pinned),
    ("app-image-pinned", "a service image Terraform sets is the app's, pinned by digest", app_image_pinned),
    ("workload-identity", "no workload identity pool, provider or grant on them changes", workload_identity),
    (
        "guarded-accounts",
        "the deploy, plan and apply accounts, grants to them, keys and impersonation roles: unchanged",
        guarded_accounts,
    ),
]


# --- The bootstrap root's guards (check --root bootstrap) ----------------------------------------------------------
# The bootstrap root (src/terraform/bootstrap) grants the pipeline's accounts what they may do; the genesis root
# (src/terraform/genesis) holds who they are, their state and plans access and the billing grant. These guards keep
# an approved bootstrap plan inside that line, whatever its code says.

# What the bootstrap made before genesis and genesis now owns: forgotten once, never destroyed (moved_to_genesis.tf).
BOOTSTRAP_FORGET_ALLOWED = frozenset(
    {
        "google_iam_workload_identity_pool.tf_plan",
        "google_iam_workload_identity_pool_provider.tf_plan",
        "google_service_account.tf_plan",
        "google_service_account_iam_member.tf_plan_from_github",
        "google_iam_workload_identity_pool.tf_apply",
        "google_iam_workload_identity_pool_provider.tf_apply",
        "google_service_account.tf_apply",
        "google_service_account_iam_member.tf_apply_from_github",
        "google_storage_bucket.tf_plans",
        "google_storage_bucket_iam_member.tf_plan_state",
        "google_storage_bucket_iam_member.tf_apply_state",
        "google_project_iam_custom_role.tf_plan_object",
        "google_storage_bucket_iam_member.tf_plan_plans",
        "google_storage_bucket_iam_member.tf_apply_plans",
        "google_billing_account_iam_member.tf_apply",
        # the bootstrap's custom roles (genesis defines every custom role) and the apply account's act-as grants
        "google_project_iam_custom_role.tf_bucket_reader",
        "google_project_iam_custom_role.tf_bucket_admin",
        "google_project_iam_custom_role.tf_service_accounts",
        "google_project_iam_custom_role.tf_repository",
        "google_project_iam_custom_role.tf_secrets",
        "google_project_iam_custom_role.tf_log_exclusions",
        "google_project_iam_custom_role.tf_log_exclusions_reader",
        "google_project_iam_custom_role.tf_budget_reader",
        "google_service_account_iam_member.tf_apply_acts_as",
    }
)
# The only resource types the bootstrap may change: additive grants on the project, the data buckets and the image
# repository. Never a custom role (genesis defines them all: who may edit a role may widen every grant of it), IAM on
# a service account, a pool, provider, account, key, bucket, billing grant or authoritative policy (an *_iam_binding
# or *_iam_policy replaces others').
BOOTSTRAP_TYPES = {
    "google_project_iam_member",
    "google_storage_bucket_iam_member",
    "google_artifact_registry_repository_iam_member",
}
GENESIS_ROLE_IDS = ("tfApplyPlanObject", "tfBootstrapResourceIam")  # roles granted only by genesis
GENESIS_MARKERS = ("workloadidentitypools/github-tf-", "-tfstate", "-tf-plans")  # its pools and buckets
BOOT_ACCOUNTS = ("registry-coffee-tf-boot-plan", "registry-coffee-tf-boot")  # never granted anything here
# Whom the bootstrap may grant to (bootstrap/iam.tf).
BOOTSTRAP_MEMBERS = ("registry-coffee-tf-plan", "registry-coffee-tf-apply", "registry-coffee-admin-run")
# serviceAccount:<id>@<project>.iam.gserviceaccount.com; the project must be the plan's own (var.project_id).
MEMBER = re.compile(
    r"serviceAccount:([a-z][a-z0-9-]{4,28}[a-z0-9])@([a-z][a-z0-9-]{4,28}[a-z0-9])\.iam\.gserviceaccount\.com"
)
# Roles the bootstrap never grants: ownership, IAM administration, impersonation, keys, billing, org policy.
ROLE_DENY = re.compile(
    r"roles/(owner|editor|resourcemanager\..*|iam\.(securityAdmin|roleAdmin|organizationRoleAdmin|"
    r"serviceAccountAdmin|serviceAccountKeyAdmin|serviceAccountTokenCreator|serviceAccountOpenIdTokenCreator|"
    r"serviceAccountUser|workloadIdentityUser|workloadIdentityPoolAdmin)|billing\..*|orgpolicy\..*|"
    r"storage\.admin|secretmanager\.(admin|secretAccessor))"
)
# Permissions no custom role of the bootstrap's holds: the same powers, by permission.
PERMISSION_DENY = re.compile(
    r"(iam\.roles\.|iam\.serviceAccountKeys\.|iam\.workloadIdentityPool|orgpolicy\.|resourcemanager\.(folders|"
    r"organizations)\.|resourcemanager\.projects\.(setIamPolicy|delete|move|update)$|billing\.accounts\.|"
    r"iam\.serviceAccounts\.(setIamPolicy|getAccessToken|signBlob|signJwt|implicitDelegation|getOpenIdToken|actAs|"
    r"delete|disable|enable|undelete)$|storage\.hmacKeys\.|storage\.objects\.|storage\.managedFolders\.|"
    r"storage\.buckets\.(setIamPolicy|delete)$|secretmanager\.versions\.access$|deploymentmanager\.|"
    r"artifactregistry\.repositories\.setIamPolicy$|run\.(services|jobs)\.setIamPolicy$|"
    r"secretmanager\.secrets\.setIamPolicy$)"
)  # project-wide, object access and bucket IAM would reach the state and plans buckets too


def _allowed_bootstrap_forget(rc: dict) -> bool:
    base = rc["address"].split("[", 1)[0]
    return (
        actions(rc) == ["forget"]
        and not moved(rc)
        and rc.get("mode", "managed") == "managed"
        and not rc.get("module_address")
        and base in BOOTSTRAP_FORGET_ALLOWED
        and base == f"{rc['type']}.{rc.get('name', '')}"
    )


def bootstrap_no_delete(plan: Plan) -> list[str]:
    """No delete or replace, and no forget but the addresses genesis adopted (BOOTSTRAP_FORGET_ALLOWED, and their
    instances), each at its own root address (never moved in from another)."""
    return [
        rc["address"]
        for rc in plan.changes
        if {"delete", "forget"} & set(actions(rc)) and not _allowed_bootstrap_forget(rc)
    ]


def genesis_boundary(plan: Plan) -> list[str]:
    """Nothing the genesis root owns changes: only additive grants on the project, the data buckets and the image
    repository (no custom role, no service account IAM), never a grant of one of genesis's roles, nothing naming its
    pools or the state or plans buckets, never a grant to the bootstrap's own accounts. An import or a move counts as
    a change."""
    bad = []
    for rc in plan.changes:
        if not touched(rc) or _allowed_bootstrap_forget(rc):
            continue
        sides = [jq(rc, "change", "before"), jq(rc, "change", "after")]
        text = [t.casefold() for t in _strings(sides)]
        role_ids = {jq(x, "role_id") for x in sides if isinstance(x, dict)}
        refuse = (
            rc["type"] not in BOOTSTRAP_TYPES
            or bool(rc.get("module_address"))
            or bool(role_ids & set(GENESIS_ROLE_IDS))
            or any(r.casefold() in t for t in text for r in GENESIS_ROLE_IDS)
            or any(m in t for t in text for m in GENESIS_MARKERS)
            or _names(text, *BOOT_ACCOUNTS)
        )
        if refuse:
            bad.append(rc["address"])
    return bad


def bootstrap_grants(plan: Plan) -> list[str]:
    """Every grant the plan makes is to the plan, apply or admin account of this plan's own project (var.project_id),
    of a role known at plan that doesn't own, administer IAM, impersonate, make keys or touch billing, and isn't one
    of genesis's own roles. A custom role in the plan (which genesis-boundary refuses anyway) holds no such
    permission, nor object access or bucket IAM. A value unknown at plan fails closed."""
    project = plan.var("project_id")
    bad = []
    for rc in plan.changes:
        if not is_change(rc) or not ({"create", "update"} & set(actions(rc))):
            continue
        after = jq(rc, "change", "after") or {}
        rtype = rc["type"]
        if rtype in CUSTOM_ROLE_TYPES:
            perms = after.get("permissions") if isinstance(after, dict) else None
            refuse = (
                unknown(rc, "permissions")
                or not isinstance(perms, list)
                or any(not isinstance(x, str) or PERMISSION_DENY.match(x) for x in perms)
            )
        elif rtype in BOOTSTRAP_TYPES:
            member, role = after.get("member"), after.get("role")
            m = MEMBER.fullmatch(member) if isinstance(member, str) else None
            refuse = (
                unknown(rc, "member")
                or unknown(rc, "role")
                or not isinstance(project, str)
                or not m
                or m[1] not in BOOTSTRAP_MEMBERS
                or m[2] != project
                or not isinstance(role, str)
                or bool(ROLE_DENY.fullmatch(role))
                or role in IMPERSONATION_ROLES
                or any(r in role for r in GENESIS_ROLE_IDS)
            )
        else:
            refuse = True  # genesis-boundary names it too
        if refuse:
            bad.append(rc["address"])
    return bad


BOOTSTRAP_GUARDS: list[tuple[str, str, Callable[[Plan], list[str]]]] = [
    (
        "no-delete-or-replace",
        "nothing is destroyed or replaced; nothing is forgotten but the addresses genesis adopted",
        bootstrap_no_delete,
    ),
    (
        "genesis-boundary",
        "only project, data-bucket and repository grants change: no custom role, account IAM or genesis resource",
        genesis_boundary,
    ),
    (
        "bootstrap-grants",
        "grants to this project's plan, apply or admin account; known roles; no owner, IAM admin, key or billing",
        bootstrap_grants,
    ),
]
ROOT_GUARDS = {"main": GUARDS, "bootstrap": BOOTSTRAP_GUARDS}


def run_guards(plan: Plan, root: str = "main") -> list[tuple[str, str, list[str]]]:
    """Every guard of the root, with every address it names already through the scrubber (or Unreadable)."""
    scrub = plan.scrubber(root)
    return [(name, what, [scrub.printable(a) for a in fn(plan)]) for name, what, fn in ROOT_GUARDS[root]]


EXPECT_ACTIONS = {
    "import": [("import", ["no-op"])],
    # a custom role adopted with its reviewed definition: unchanged, or updated in place to it (never replaced); a run
    # resumed after the import was recorded but the update failed plans the update alone
    "import~update": [("import", ["no-op"]), ("import", ["update"]), ("plan", ["update"])],
    # adopted unchanged, though Terraform calls it an update: only its own record differs (_real_changes)
    "import~record": [("import", ["no-op"]), ("import", ["update"]), ("plan", ["update"])],
    # adopted and replaced with create_before_destroy: the new grant first, then the old one; a run resumed between
    # the two deletes the old one, left deposed
    "import+create+delete": [("import", ["create", "delete"]), ("deposed", ["delete"])],
    # new; a create that failed part way leaves the object tainted, and the next run replaces it
    "create": [("plan", ["create"]), ("tainted", ["delete", "create"])],
    # a later genesis change to something genesis already manages (a custom role's permissions, say)
    "update": [("plan", ["update"])],
}


def _expect_kind(rc: dict) -> str:
    if rc.get("deposed"):
        return "deposed"
    if importing(rc):
        return "import"
    if rc.get("action_reason") == "replace_because_tainted":
        return "tainted"
    return "plan"


def _real_changes(rc: dict) -> list[str]:
    """The attributes (names only, never values) an update really changes at Google; [] when it changes none: every
    value is the same (Terraform only marks one sensitive), or only `terraform_labels` differs, the provider's record
    of its labels, and it becomes the labels the object already has. A value Terraform can't know yet is a change."""
    before, after = jq(rc, "change", "before"), jq(rc, "change", "after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return ["(unreadable)"]
    unknown_after = jq(rc, "change", "after_unknown") or {}
    if not isinstance(unknown_after, dict):
        return ["(unknown until apply)"]
    differ = {k for k in before.keys() | after.keys() if not jq_equal(before.get(k), after.get(k))}
    differ |= {k for k, v in unknown_after.items() if _any_true(v)}
    labels = before.get("effective_labels")
    if differ == {"terraform_labels"} and labels and jq_equal(after.get("terraform_labels"), labels):
        return []
    return sorted(k if ATTRIBUTE.fullmatch(k) else "(unprintable)" for k in differ)


ATTRIBUTE = re.compile(r"[a-z][a-z0-9_]{0,60}")


def _any_true(value) -> bool:
    if isinstance(value, dict | list):
        return any(_any_true(v) for v in (value.values() if isinstance(value, dict) else value))
    return value is not None and value is not False


def _against_line(rc: dict, action: str, printable) -> str:
    """One planned change against its expected line's action: "todo", "done" (already in the state) or what is off."""
    kind, address = _expect_kind(rc), rc["address"]
    if moved(rc):
        return f"unexpected: move {printable(address)}"
    if kind == "plan" and actions(rc) == ["no-op"]:
        return "done"
    if (kind, actions(rc)) not in EXPECT_ACTIONS[action]:
        return f"unexpected: {kind}+{'+'.join(actions(rc))} {printable(address)}"
    real = _real_changes(rc) if action == "import~record" and actions(rc) == ["update"] else []
    if real:
        return f"unexpected: {kind}+update {printable(address)} changes {', '.join(real)}"
    return "todo"


def expect_text(expected: str, plan: Plan) -> tuple[str, bool]:
    """The plan's change set against EXPECTED's "<action> <address>" lines (# comments and blanks ignored); the
    actions and what each accepts are EXPECT_ACTIONS. A line is also met by its address already in the state
    unchanged (no-op, not importing): a run after a partial apply does what is left. Anything else fails: a change the
    file doesn't name, a different action, a moved resource, a line the plan lacks. Output changes are not resources
    and are not compared. PASS says how many lines are left to apply; 0 means there is nothing to do."""
    want: dict[str, str] = {}
    out = []
    for line in expected.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        action, _, address = line.partition(" ")
        address = address.strip()
        if action not in EXPECT_ACTIONS or not address or address in want:
            out.append("unreadable line in the expected changes")
            continue
        want[address] = action
    scrub = plan.scrubber()
    todo: set[str] = set()
    done: set[str] = set()
    seen = set()
    for rc in plan.changes:
        address = rc["address"]
        if rc.get("mode") == "data" and actions(rc) == ["read"]:
            continue
        seen.add(address)
        kind = _expect_kind(rc)
        if address not in want:
            if touched(rc) or kind == "deposed":
                out.append(f"unexpected: {kind}+{'+'.join(actions(rc))} {scrub.printable(address)}")
            continue
        verdict = _against_line(rc, want[address], scrub.printable)
        if verdict == "todo":
            todo.add(address)
        elif verdict == "done":
            done.add(address)  # applied by an earlier run
        else:
            out.append(verdict)
    out += [f"missing: {want[a]} {scrub.printable(a)}" for a in sorted(set(want) - seen)]
    if out:
        return "FAIL expected-changes\n" + "\n".join(out) + "\n", True
    done -= todo  # a half-done replace: the new grant is in the state, the old one still to delete
    return (
        f"PASS expected-changes: {len(want)} expected, {len(todo)} to apply, {len(done)} already in the state\n",
        False,
    )


def changed_paths(before, after, unknown_after, prefix: str = "", depth: int = 5) -> list[str]:
    """Where `before` and `after` differ, as attribute paths (list indexes dropped), at most `depth` deep."""
    if depth == 0 or not (isinstance(after, dict | list) or isinstance(before, dict | list)):
        return [prefix] if prefix else []
    if isinstance(after, list) or isinstance(before, list):
        b, a = before if isinstance(before, list) else [], after if isinstance(after, list) else []
        u = unknown_after if isinstance(unknown_after, list) else []
        if len(a) != len(b) or not all(isinstance(x, dict) for x in a + b):
            return [prefix] if prefix else []
        out = []
        for i in range(len(a)):
            out += changed_paths(b[i], a[i], u[i] if i < len(u) else None, prefix, depth)
        return out
    b, a = before if isinstance(before, dict) else {}, after if isinstance(after, dict) else {}
    u = unknown_after if isinstance(unknown_after, dict) else {}
    out = []
    for key in sorted(set(a) | set(b) | {k for k, v in u.items() if v is True}):
        if jq_equal(b.get(key), a.get(key)) and u.get(key) is not True:
            continue
        path = f"{prefix}.{key}" if prefix else str(key)
        if u.get(key) is True or not isinstance(a.get(key), dict | list):
            out.append(path)
        else:
            out += changed_paths(b.get(key), a.get(key), u.get(key), path, depth - 1) or [path]
    return out


PERMISSION = re.compile(r"[a-z][a-zA-Z0-9]*(\.[a-zA-Z0-9]+){2,3}")


def _permission_changes(rc: dict) -> str:
    """A custom role's permissions added and removed, by name (a permission's shape only; anything else is counted)."""
    before = jq(rc, "change", "before", "permissions") or []
    after = jq(rc, "change", "after", "permissions") or []
    if not isinstance(before, list) or not isinstance(after, list):
        return " (permissions: not readable)"
    added = sorted(set(map(str, after)) - set(map(str, before)))
    removed = sorted(set(map(str, before)) - set(map(str, after)))
    shown = [f"+{p}" for p in added if PERMISSION.fullmatch(p)] + [
        f"-{p}" for p in removed if PERMISSION.fullmatch(p)
    ]
    hidden = len(added) + len(removed) - len(shown)
    if not shown and not hidden:
        return ""
    return " (permissions " + " ".join(shown) + (f", {hidden} not shown" if hidden else "") + ")"


def _what_changes(rc: dict, scrub: Scrubber) -> str:
    perms = _permission_changes(rc) if rc["type"] in CUSTOM_ROLE_TYPES and is_change(rc) else ""
    if actions(rc) != ["update"]:
        return perms
    paths = changed_paths(
        jq(rc, "change", "before"), jq(rc, "change", "after"), jq(rc, "change", "after_unknown")
    )
    shown = sorted({p for p in (scrub.attribute(x) for x in paths) if p})
    hidden = len(set(paths)) - len(shown)
    if not shown and not hidden:
        return perms
    more = f", and {hidden} more not shown" if hidden else ""
    return f": {', '.join(shown[:8])}" + (f", +{len(shown) - 8}" if len(shown) > 8 else "") + more + perms


# The Cloud Run services each deploy rolls out with gcloud, which names a new revision. The config leaves
# template.revision unset (so Cloud Run names each revision Terraform makes), so after a deploy every plan shows
# `template.revision -> null` on them, and nothing else changed.
DEPLOYED_SERVICES = {"google_cloud_run_v2_service.app": "app", "google_cloud_run_v2_service.admin": "admin",
                     "google_cloud_run_v2_service.admin[0]": "admin"}  # fmt: skip


def _any_unknown(value) -> bool:
    if value is True:
        return True
    if isinstance(value, dict):
        return any(_any_unknown(v) for v in value.values())
    if isinstance(value, list):
        return any(_any_unknown(v) for v in value)
    return False


def _without_revision(value):
    """A copy of a service's values with each template's revision taken out, or None if the shape is unexpected."""
    if not isinstance(value, dict) or not isinstance(value.get("template"), list):
        return None
    templates = []
    for t in value["template"]:
        if not isinstance(t, dict):
            return None
        templates.append({k: v for k, v in t.items() if k != "revision"})
    return {**value, "template": templates}


def revision_only(rc: dict) -> bool:
    """True only for an in-place update of a deployed service whose one difference is template[*].revision going
    from a name to null: same address, no move, import or module, no unknown value, nothing else in before and
    after (sensitivity included)."""
    change = rc.get("change") or {}
    before, after = change.get("before"), change.get("after")
    if (
        rc.get("address") not in DEPLOYED_SERVICES
        or rc.get("mode", "managed") != "managed"
        or rc.get("type") != "google_cloud_run_v2_service"
        or rc.get("module_address")
        or moved(rc)
        or importing(rc)
        or rc.get("deposed")
        or change.get("replace_paths")
        or change.get("generated_config")
        or actions(rc) != ["update"]
        or _any_unknown(change.get("after_unknown"))
        or not jq_equal(change.get("before_sensitive"), change.get("after_sensitive"))
    ):
        return False
    b, a = _without_revision(before), _without_revision(after)
    if b is None or a is None or len(before["template"]) != len(after["template"]) or not jq_equal(b, a):
        return False
    pairs = list(zip(before["template"], after["template"], strict=True))
    revised = [
        (x.get("revision"), y.get("revision"))
        for x, y in pairs
        if not jq_equal(x.get("revision"), y.get("revision"))
    ]
    return bool(revised) and all(isinstance(old, str) and new is None for old, new in revised)


def revision_only_services(plan: Plan) -> list[str] | None:
    """The services ("app", "admin") whose deploy-set revision name is the plan's only change, or None when the plan
    is material: some change isn't revision_only, an output changes, or there is no change at all (a plan Terraform
    says changes something must show what). An output_changes of the wrong shape is Unreadable."""
    outputs = jq(plan.raw, "output_changes")
    if outputs is not None and not isinstance(outputs, dict):
        raise Unreadable("output_changes has the wrong shape")
    if isinstance(outputs, dict) and any(jq(v, "actions") != ["no-op"] for v in outputs.values()):
        return None
    changed = [rc for rc in plan.changes if touched(rc) or rc.get("deposed")]
    if not changed or not all(revision_only(rc) for rc in changed):
        return None
    found = {DEPLOYED_SERVICES[rc["address"]] for rc in changed}
    return [s for s in ("app", "admin") if s in found]


def material(plan: Plan) -> bool:
    """Whether the plan changes anything that needs an approval (see revision_only_services)."""
    return revision_only_services(plan) is None


def revision_note(services: list[str]) -> str:
    names = {"app": "the app's", "admin": "the admin service's"}
    who = " and ".join(names[s] for s in services)
    return f"Only {who} revision name (set by each deploy): nothing to approve."


def render(plan: Plan, root: str = "main", material_note: bool = False) -> str:
    scrub = plan.scrubber(root)
    changed = sorted((rc for rc in plan.changes if touched(rc)), key=lambda rc: rc["address"])
    lines = ["### Guards", ""]
    for name, what, bad in run_guards(plan, root):
        lines.append(f"- {'FAIL' if bad else 'pass'} `{name}`: {what}")
        lines += [f"  - `{b}`" for b in bad]
    lines += ["", "### Changes", ""]
    for rc in changed:
        lines.append(
            f"- `{'+'.join(actions(rc))}` `{scrub.printable(rc['address'])}`"
            + (f" (moved from `{scrub.printable(rc['previous_address'])}`)" if moved(rc) else "")
            + (" (import)" if importing(rc) else "")
            + _what_changes(rc, scrub)
        )
    if not changed:
        lines.append("No changes.")
    elif material_note:
        try:
            services = revision_only_services(plan)
        except Unreadable:
            services = None  # the change list still renders; only the note is left out
        if services:
            lines += ["", revision_note(services) + " `terraform-apply` skips it."]
    counts: dict[str, int] = {}
    for rc in changed:
        counts["+".join(actions(rc))] = counts.get("+".join(actions(rc)), 0) + 1
    lines += ["", "### Totals", ""]
    lines.append(", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) if counts else "0 changes")
    return "\n".join(lines) + "\n"


def check_text(plan: Plan, root: str = "main") -> tuple[str, bool]:
    results = run_guards(plan, root)
    out = [
        f"{'FAIL' if bad else 'PASS'} {name}" + (": " + ", ".join(bad) if bad else "")
        for name, _, bad in results
    ]
    return "\n".join(out) + "\n", any(bad for _, _, bad in results)


def errors_text(step: str, log: str, env: dict[str, str], root: str = "main") -> str:
    """A failed Terraform step's log, reduced to what can't hold a value: a fixed message with the error count, the
    file:line of each error, and the resource addresses that pass the scrubber (TF_VAR_* values, and the genesis
    run's owner access token, as the secrets)."""
    scrub = Scrubber(
        (v for k, v in env.items() if k.startswith("TF_VAR_") or k == "GOOGLE_OAUTH_ACCESS_TOKEN"),
        BOOTSTRAP_ADDRESS if root == "bootstrap" else ADDRESS,
    )
    lines = log.splitlines()
    count = sum(1 for line in lines if re.match(r"^\W*Error: ", line))
    out = [
        f"::error::terraform {step} failed ({count} error{'s' if count != 1 else ''}). Terraform's own messages are"
        " not shown here: they can hold values from the plan. Run it in a shell for the details."
    ]
    seen = set()
    for line in lines:
        where = re.match(r"^\W*on (\S+) line ([0-9]+)", line)
        what = re.match(r"^\W*with (\S+),$", line)
        if where and FILE.fullmatch(where[1]):
            item = f"  at {where[1]}:{where[2]}"
        elif what:
            try:
                item = f"  resource {scrub.printable(what[1])}"
            except Unreadable:
                item = "  resource (not shown: it doesn't pass the scrubber)"
        elif step == "fmt" and FILE.fullmatch(line.strip()):
            item = f"  not formatted: {line.strip()}"
        else:
            continue
        if item not in seen:
            seen.add(item)
            out.append(item)
    return "\n".join(out) + "\n"


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def main(argv: list[str]) -> int:
    root = "main"
    if len(argv) == 5 and argv[0] == "errors" and argv[1] == "--root" and argv[2] in ROOT_GUARDS:
        root, argv = argv[2], [argv[0], argv[3], argv[4]]
    if len(argv) == 3 and argv[0] == "errors" and argv[1] in STEPS:
        try:
            log = _read(argv[2])
        except OSError:
            log = ""
        sys.stdout.write(errors_text(argv[1], log, dict(os.environ), root))
        return PASS
    if len(argv) == 4 and argv[0] in ("check", "render") and argv[1] == "--root" and argv[2] in ROOT_GUARDS:
        root, argv = argv[2], [argv[0], argv[3]]
    expected = None
    if len(argv) == 3 and argv[0] == "expect":
        try:
            expected = _read(argv[1])
        except OSError:
            print("tf_plan_guard: refusing: cannot read the expected changes", file=sys.stderr)
            return UNREADABLE
        argv = [argv[0], argv[2]]
    note = len(argv) == 3 and argv[:2] == ["render", "--material-note"]
    if note:
        argv = ["render", argv[2]]
    if len(argv) != 2 or argv[0] not in ("check", "render", "expect", "material"):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return UNREADABLE
    command, path = argv
    try:
        plan = load(_read(path))
        if command == "render":
            sys.stdout.write(render(plan, root, material_note=note))
            return PASS
        if command == "material":
            services = revision_only_services(plan)
            print("material" if services is None else f"revision-only: {revision_note(services)}")
            return PASS
        out, failed = expect_text(expected, plan) if command == "expect" else check_text(plan, root)
    except (OSError, Unreadable) as e:
        reason = e if isinstance(e, Unreadable) else "cannot read the plan file"
        print(f"tf_plan_guard: refusing: {reason}", file=sys.stderr)
        return UNREADABLE
    except Exception:  # any other shape the guard didn't foresee: fixed text, never the input, and exit 2
        print("tf_plan_guard: refusing: the plan has a shape the guard doesn't understand", file=sys.stderr)
        return UNREADABLE
    sys.stdout.write(out)
    return FAIL if failed else PASS


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
