"""`tf_plan_guard.py material`: a plan whose only change is the revision name a deploy gave a Cloud Run service
(`template.revision -> null` on the app or admin service) needs no approval, and terraform-apply skips it. Anything
else is material, the revision then riding along in the listed changes.

Why not `ignore_changes` on the revision: Terraform would then send the deploy's existing revision name with any later
template change (an env var, a secret, scaling), which Cloud Run is expected to refuse (#295's review).
"""

import copy
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "tf_plan_guard.py"
APPLY = ROOT / ".github" / "workflows" / "terraform-apply.yml"

_spec = importlib.util.spec_from_file_location("tf_plan_guard_material", SCRIPT)
guard = importlib.util.module_from_spec(_spec)
sys.modules["tf_plan_guard_material"] = guard
_spec.loader.exec_module(guard)

IMAGE = "us-central1-docker.pkg.dev/coffee-data-tracker/registry-coffee/app@sha256:" + "a" * 64
VARIABLES = {n: {"value": v} for n, v in (
    ("region", "us-central1"), ("project_id", "coffee-data-tracker"), ("service", "registry-coffee"),
    ("ingest_image", "us-central1-docker.pkg.dev/coffee-data-tracker/registry-coffee/ingest@sha256:" + "b" * 64),
)}  # fmt: skip


def _service(revision, env=("A",), image=IMAGE) -> dict:
    return {
        "name": "registry-coffee",
        "template": [
            {
                "revision": revision,
                "containers": [{"image": image, "env": [{"name": n, "value": "x"} for n in env]}],
                "scaling": [{"max_instance_count": 2}],
            }
        ],
    }


def _rc(
    address="google_cloud_run_v2_service.app", before=None, after=None, actions=("update",), **extra
) -> dict:
    rc = {
        "address": address,
        "mode": "managed",
        "type": "google_cloud_run_v2_service",
        "name": address.split(".")[1].split("[")[0],
        "change": {
            "actions": list(actions),
            "before": before if before is not None else _service("registry-coffee-00042-abc"),
            "after": after if after is not None else _service(None),
            "after_unknown": {},
            "before_sensitive": {},
            "after_sensitive": {},
        },
    }
    rc.update(extra)
    return rc


def _plan(*changes, outputs=None) -> dict:
    d = {"format_version": "1.2", "variables": VARIABLES, "resource_changes": list(changes)}
    if outputs is not None:
        d["output_changes"] = outputs
    return d


def _material(d: dict) -> bool:
    return guard.material(guard.load(json.dumps(d)))


def test_the_apps_revision_alone_is_not_material():
    assert not _material(_plan(_rc()))


def test_the_admins_revision_alone_is_not_material():
    assert not _material(_plan(_rc("google_cloud_run_v2_service.admin[0]")))
    assert not _material(_plan(_rc(), _rc("google_cloud_run_v2_service.admin[0]")))  # both at once


def test_a_revision_and_an_env_change_is_material():
    assert _material(_plan(_rc(after=_service(None, env=("A", "EMAIL_ENABLED")))))


def test_an_image_change_is_material():
    assert _material(_plan(_rc(after=_service(None, image=IMAGE.replace("a" * 64, "b" * 64)))))


def test_another_resource_is_material():
    other = {"address": "google_monitoring_alert_policy.x", "mode": "managed", "type": "google_monitoring_alert_policy",
             "name": "x", "change": {"actions": ["create"], "before": None, "after": {}, "after_unknown": {}}}  # fmt: skip
    assert _material(_plan(_rc(), other))


def test_a_revision_not_going_to_null_is_material():
    assert _material(_plan(_rc(after=_service("registry-coffee-00043-xyz"))))  # a name set by the config
    assert _material(_plan(_rc(before=_service(None), after=_service("registry-coffee-00043-xyz"))))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda rc: rc.update(address="google_cloud_run_v2_service.other"),  # another service
        lambda rc: rc["change"].update(actions=["delete", "create"]),  # a replace
        lambda rc: rc.update(previous_address="google_cloud_run_v2_service.old"),  # a move
        lambda rc: rc["change"].update(importing={"id": "x"}),  # an import
        lambda rc: rc.update(module_address="module.x"),  # in a module
        lambda rc: rc["change"].update(after_unknown={"uri": True}),  # a value unknown at plan
        lambda rc: rc["change"].update(after_sensitive={"template": [{"revision": True}]}),  # sensitivity
        lambda rc: rc["change"]["after"].update(labels={"a": "b"}),  # anything else on the service
        lambda rc: rc["change"].update(before=_service(None)),  # no revision difference at all
        lambda rc: rc["change"].update(actions=["create"], before=None),  # a create
        lambda rc: rc["change"].update(actions=["delete"], after=None),  # a delete
        lambda rc: rc["change"].update(actions=["forget"]),  # a forget
        lambda rc: rc.update(type="google_cloud_run_service"),  # another type at the same address
        lambda rc: rc.update(mode="data"),  # a data source at the same address
        lambda rc: rc["change"]["after"]["template"][0].update(revision=""),  # revision -> ""
        lambda rc: rc["change"]["after"]["template"].append(
            copy.deepcopy(rc["change"]["after"]["template"][0])
        ),
        lambda rc: rc["change"].update(  # a nested value unknown at plan
            after_unknown={"template": [{"containers": [{"env": [{"value": True}]}]}]}
        ),
        lambda rc: rc.update(deposed="00000001"),  # a deposed object
        lambda rc: rc["change"].update(replace_paths=[["template"]]),
        lambda rc: rc["change"].update(generated_config="x"),
    ],
)
def test_anything_else_on_those_services_is_material(mutate):
    rc = _rc()
    mutate(rc)
    assert _material(_plan(rc))


def test_an_output_change_is_material():
    assert _material(_plan(_rc(), outputs={"x": {"actions": ["update"], "before": 1, "after": 2}}))
    assert not _material(_plan(_rc(), outputs={"x": {"actions": ["no-op"], "before": 1, "after": 1}}))


def test_the_command_prints_its_verdict_and_render_says_nothing_to_approve(tmp_path):
    note = "revision-only: Only the app's revision name (set by each deploy): nothing to approve."
    for d, word in ((_plan(_rc()), note), (_plan(_rc(after=_service(None, env=()))), "material")):
        p = tmp_path / "plan.json"
        p.write_text(json.dumps(d))
        r = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "material", str(p)], capture_output=True, text=True
        )
        assert (r.returncode, r.stdout) == (0, f"{word}\n"), r.stderr
    out = guard.render(guard.load(json.dumps(_plan(_rc()))), material_note=True)
    assert "`update` `google_cloud_run_v2_service.app`: template.revision" in out  # still listed
    assert "Only the app's revision name (set by each deploy): nothing to approve." in out
    out = guard.render(guard.load(json.dumps(_plan(_rc(after=_service(None, env=()))))), material_note=True)
    assert "nothing to approve" not in out and "template.revision" in out  # rides along, visible


@pytest.mark.parametrize("text", ["{}", json.dumps(_plan(_rc(), outputs=["not", "a", "dict"]))])
def test_an_unreadable_plan_exits_2(tmp_path, text):
    p = tmp_path / "plan.json"
    p.write_text(text)
    r = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "material", str(p)], capture_output=True, text=True
    )
    assert r.returncode == 2 and r.stdout == ""


def test_a_bad_output_changes_shape_leaves_the_note_out_but_still_renders():
    out = guard.render(guard.load(json.dumps(_plan(_rc(), outputs=["x"]))), material_note=True)
    assert "template.revision" in out and "nothing to approve" not in out


def test_the_note_names_the_service_that_changed():
    admin = _rc("google_cloud_run_v2_service.admin[0]")
    for changes, who in (([_rc()], "the app's"), ([admin], "the admin service's"),
                         ([_rc(), admin], "the app's and the admin service's")):  # fmt: skip
        out = guard.render(guard.load(json.dumps(_plan(*changes))), material_note=True)
        assert f"Only {who} revision name (set by each deploy): nothing to approve." in out
    assert "nothing to approve" not in guard.render(guard.load(json.dumps(_plan(admin))))  # only when asked


# --- terraform-apply.yml's plan step, run with Terraform and gcloud stand-ins -------------------------------------

TERRAFORM = """#!/bin/sh
for a in "$@"; do
  case "$a" in
    init) exit 0 ;;
    plan) for b in "$@"; do case "$b" in -out=*) : > "${b#-out=}" ;; esac; done; exit 2 ;;
    show) cat "$FAKE_PLAN_JSON"; exit 0 ;;
  esac
done
exit 1
"""


def _plan_step() -> str:
    wf = yaml.safe_load(APPLY.read_text())
    return next(s for s in wf["jobs"]["plan"]["steps"] if s.get("id") == "plan")["run"]


def _run_plan_step(tmp_path: Path, d: dict) -> tuple[subprocess.CompletedProcess, dict, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "terraform").write_text(TERRAFORM)
    (bindir / "gcloud").write_text("#!/bin/sh\necho 1234\n")
    for f in ("terraform", "gcloud"):
        (bindir / f).chmod(0o755)
    (bindir / "python3").symlink_to(sys.executable)
    (tmp_path / "plan.json").write_text(json.dumps(d))
    temp = tmp_path / "rt"
    temp.mkdir()
    for f in ("output", "summary"):
        (tmp_path / f).write_text("")
    wf = yaml.safe_load(APPLY.read_text())
    env = {
        **{k: str(v) for k, v in wf["env"].items()},
        "PATH": f"{bindir}:{Path(shutil.which('jq') or '/usr/bin/jq').parent}:/usr/bin:/bin",
        "RUNNER_TEMP": str(temp),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "FAKE_PLAN_JSON": str(tmp_path / "plan.json"),
        "TF_STATE_BUCKET": "a-bucket",
        "TF_VAR_billing_account": "000000-AAAAAA-111111",
        "TF_VAR_owner_email": "owner@example.com",
        "TF_VAR_ingest_schedule_enabled": "false",
    }
    r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _plan_step()], cwd=ROOT, env=env,
                       capture_output=True, text=True)  # fmt: skip
    out = dict(line.partition("=")[::2] for line in (tmp_path / "output").read_text().splitlines())
    return r, out, (tmp_path / "summary").read_text()


@pytest.mark.skipif(not shutil.which("jq"), reason="the plan step uses jq")
def test_the_apply_job_is_skipped_for_a_revision_only_plan(tmp_path):
    r, out, summary = _run_plan_step(tmp_path, _plan(_rc()))
    assert r.returncode == 0, r.stdout + r.stderr
    assert out["changed"] == "false" and "changeset" not in out
    assert "Only the app's revision name (set by each deploy): nothing to approve." in summary
    assert not (tmp_path / "rt" / "tfplan").exists() and not (tmp_path / "rt" / "plan.json").exists()
    wf = yaml.safe_load(APPLY.read_text())
    # and never on a drift check (tests/test_tf_drift.py)
    assert wf["jobs"]["apply"]["if"] == "needs.plan.outputs.changed == 'true' && !inputs.drift_check"
    save = next(s for s in wf["jobs"]["plan"]["steps"] if s.get("id") == "save")
    assert save["if"] == "steps.plan.outputs.changed == 'true'"


@pytest.mark.skipif(not shutil.which("jq"), reason="the plan step uses jq")
def test_a_material_plan_still_goes_to_approval(tmp_path):
    d = _plan(_rc(after=_service(None, env=("A", "EMAIL_ENABLED"))))
    r, out, _ = _run_plan_step(tmp_path, copy.deepcopy(d))
    assert r.returncode == 0, r.stdout + r.stderr
    assert out["changed"] == "true" and len(out["changeset"]) == 64
    assert (tmp_path / "rt" / "tfplan").exists()  # kept for the save step


@pytest.mark.skipif(not shutil.which("jq"), reason="the plan step uses jq")
def test_a_plan_material_cant_read_fails_the_step_with_its_message(tmp_path):
    r, out, summary = _run_plan_step(tmp_path, _plan(_rc(), outputs=["x"]))  # check passes, material exits 2
    assert r.returncode == 1
    assert "::error::Couldn't tell whether the plan changes anything" in r.stdout
    assert "changed" not in out and "nothing to approve" not in summary
    assert not (tmp_path / "rt" / "tfplan").exists() and not (tmp_path / "rt" / "plan.json").exists()


def test_the_pr_comment_asks_for_the_note_and_break_glass_does_not():
    assert "render --material-note" in (ROOT / ".github/workflows/terraform-plan.yml").read_text()
    glass = ROOT / "scripts" / "tf_break_glass.sh"
    if glass.exists():
        assert "--material-note" not in glass.read_text()
