"""RUNBOOK §4's pinning block and docs/ingestion/verified-ingest-image.sh fail closed: with stand-in `gcloud`, `gh`
and `git`, anything short of a found, well-formed, verified digest pins nothing, even when the lines are pasted
into an interactive shell that carries on after an error and already holds an older $PINNED."""

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SHA = "1" * 40
DIGEST = "sha256:" + "a" * 64
REPO = "us-central1-docker.pkg.dev/example-project/registry-coffee/ingest"
STALE = f"{REPO}@sha256:{'b' * 64}"  # what an earlier paste left in the shell

STUBS = {
    "git": f"""case "$*" in
  "rev-parse HEAD") echo {SHA} ;;
  "rev-parse --short=12 HEAD") echo {SHA[:12]} ;;
esac""",
    "gcloud": """echo "gcloud $*" >> "$CALLS"
case "$*" in
  *"images describe"*) [ -n "${DESCRIBE_FAILS:-}" ] && { echo "NOT_FOUND" >&2; exit 1; }; echo "$DESCRIBE_PRINTS" ;;
esac""",
    "gh": """echo "gh $*" >> "$CALLS"
[ -z "${VERIFY_FAILS:-}" ]""",
}

FAILURES = {
    "lookup empty": {"DESCRIBE_PRINTS": ""},
    "lookup error": {"DESCRIBE_FAILS": "1"},
    "malformed digest": {"DESCRIBE_PRINTS": "sha256:abc"},
    "a tag, not a digest": {"DESCRIBE_PRINTS": "latest"},
    "attestation fails": {"VERIFY_FAILS": "1"},
}


def pin_block() -> str:
    text = (ROOT / "docs/ingestion/RUNBOOK.md").read_text()
    block = re.search(r"# pin-block: begin[^\n]*\n(.*?)# pin-block: end", text, re.S).group(1)
    return "\n".join(line.strip() for line in block.splitlines()) + "\n"


def run(tmp_path, block: str, interactive: bool, **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in STUBS.items():
        path = bin_dir / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    calls = tmp_path / "calls"
    calls.write_text("")
    full_env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "CALLS": str(calls),
        "REGION": "us-central1",
        "IMAGE": f"{REPO}:latest",
        "PINNED": STALE,
        "DESCRIBE_PRINTS": DIGEST,
        **env,
    }
    # An interactive shell doesn't exit at `${VAR:?}` or a failed command: it runs the next pasted line.
    script = block + 'echo "after: PINNED=${PINNED-}"\n'
    command = ["bash", "--norc", "--noprofile", "-i"] if interactive else ["bash"]
    done = subprocess.run(
        command, input=script, capture_output=True, text=True, cwd=ROOT, env=full_env, timeout=60
    )
    return done, calls.read_text()


def test_the_block_in_the_runbook_is_the_one_tested():
    block = pin_block()
    assert "unset PINNED" in block.splitlines()[0]
    assert "verified-ingest-image.sh" in block and "tags add" in block
    runbook = (ROOT / "docs/ingestion/RUNBOOK.md").read_text()
    assert '|| echo "STOP' not in runbook  # a check that prints and carries on
    assert (
        'terraform plan -var-file=ci.tfvars -var ingest_image="${PINNED:?' in runbook
        and "rm -f ingest.plan" in runbook
    )


@pytest.mark.parametrize("interactive", [False, True])
def test_a_verified_image_is_printed_and_tagged(tmp_path, interactive):
    done, calls = run(tmp_path, pin_block(), interactive)
    assert f"pin: {REPO}@{DIGEST}" in done.stdout
    assert f"after: PINNED={REPO}@{DIGEST}" in done.stdout
    assert f"tags add {REPO}@{DIGEST} {REPO}:pinned-{SHA[:12]}" in calls
    assert f"--source-digest {SHA}" in calls and "--source-ref refs/heads/main" in calls


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize("failure", FAILURES)
def test_any_failure_pins_nothing(tmp_path, failure, interactive):
    done, calls = run(tmp_path, pin_block(), interactive, **FAILURES[failure])
    assert "tags add" not in calls
    assert (
        "pin: " not in done.stdout and "sha256:" not in done.stdout
    )  # nothing to copy, the stale value included
    if interactive:
        assert "after: PINNED=\n" in done.stdout  # the shell carried on, with nothing in $PINNED
    else:
        assert done.returncode != 0 and "after:" not in done.stdout


@pytest.mark.parametrize("failure", FAILURES)
def test_the_script_exits_nonzero_and_prints_nothing(tmp_path, failure):
    script = f'docs/ingestion/verified-ingest-image.sh "{REPO}"\n'
    done, _ = run(tmp_path, script, False, **FAILURES[failure])
    assert "STOP" in done.stderr
    assert not [line for line in done.stdout.splitlines() if not line.startswith("after:")]
    done, _ = run(tmp_path, script + "exit $?\n", False, **FAILURES[failure])
    assert done.returncode != 0


def test_the_script_refuses_a_tagged_image_name_and_a_short_commit(tmp_path):
    for args in (f'"{REPO}:latest"', f'"{REPO}" abc123'):
        done, calls = run(tmp_path, f"docs/ingestion/verified-ingest-image.sh {args}; exit $?\n", False)
        assert done.returncode != 0 and "sha256:" not in done.stdout and "gh " not in calls


# --- ci.tfvars is the image's one source --------------------------------------------------------------------------

WORKFLOWS = ROOT / ".github" / "workflows"
CI_TFVARS = ROOT / "src" / "terraform" / "ci.tfvars"
PIN = re.compile(
    r'^ingest_image = "us-central1-docker\.pkg\.dev/coffee-data-tracker/registry-coffee/ingest@sha256:[0-9a-f]{64}"$',
    re.M,
)


def test_ci_tfvars_pins_the_ingest_image_once_by_digest():
    text = CI_TFVARS.read_text()
    assert len(PIN.findall(text)) == 1
    assert len(re.findall(r"^\s*ingest_image\s*=", text, re.M)) == 1


@pytest.mark.parametrize("workflow", sorted(p.name for p in WORKFLOWS.glob("*.yml")))
def test_no_workflow_reads_the_image_from_anywhere_else(workflow):
    """A TF_VAR_INGEST_IMAGE repository variable left behind must never reach a plan, an apply or a check again."""
    text = (WORKFLOWS / workflow).read_text()
    for name in ("TF_VAR_INGEST_IMAGE", "TF_VAR_ingest_image", "S_INGEST_IMAGE"):
        assert name not in text, f"{workflow} mentions {name}"


def _post_apply_check() -> str:
    import yaml

    wf = yaml.safe_load((WORKFLOWS / "terraform-apply.yml").read_text())
    steps = [s for job in wf["jobs"].values() for s in job.get("steps", [])]
    return next(s["run"] for s in steps if s.get("name") == "Every job runs the pinned image")


@pytest.mark.parametrize("live,ok", [("pin", True), ("other", False)])
def test_the_post_apply_check_compares_against_ci_tfvars(tmp_path, live, ok):
    pin = PIN.search(CI_TFVARS.read_text()).group(0).split('"')[1]
    image = pin if live == "pin" else pin[:-1] + ("0" if pin[-1] != "0" else "1")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(
        '#!/bin/bash\ncase "$*" in\n  *"jobs list"*) printf "build\\nmerge\\n" ;;\n'
        f'  *"jobs describe"*) echo "{image}" ;;\nesac\n'
    )
    gcloud.chmod(0o755)
    done = subprocess.run(
        ["bash", "-e", "-c", _post_apply_check()],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "TF_ROOT": "src/terraform", "REGION": "us-central1"},
    )
    assert (done.returncode == 0) is ok, done.stdout + done.stderr
    assert ("ok  build" in done.stdout) is ok


def test_the_post_apply_check_refuses_a_missing_or_doubled_pin(tmp_path):
    root = tmp_path / "src" / "terraform"
    root.mkdir(parents=True)
    line = PIN.search(CI_TFVARS.read_text()).group(0)
    for body in ("", line + "\n" + line + "\n", 'ingest_image = "registry-coffee/ingest:latest"\n'):
        (root / "ci.tfvars").write_text(body)
        done = subprocess.run(
            ["bash", "-e", "-c", _post_apply_check()],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "TF_ROOT": "src/terraform", "REGION": "us-central1"},
        )
        assert done.returncode == 1 and "doesn't pin ingest_image" in done.stdout


# --- deploy.yml keeps the pinned ingest image (the registry deletes images over 30 days old unless tagged pinned*) --


def _keep_ingest_step() -> dict:
    import yaml

    wf = yaml.safe_load((WORKFLOWS / "deploy.yml").read_text())
    (step,) = [
        s for s in wf["jobs"]["deploy"]["steps"] if s.get("name") == "Keep the ingest jobs' pinned image"
    ]
    return step


def test_deploy_keeps_the_pinned_ingest_image_and_never_deploys_it():
    step = _keep_ingest_step()
    run = step["run"]
    assert "src/terraform/ci.tfvars" in run and 'tag="pinned-ingest-' in run
    assert 'tags add "$pin" "$repo:$tag"' in run
    assert "run jobs" not in run and "run deploy" not in run
    assert "!cancelled()" in step["if"] and "steps.push.outcome == 'success'" in step["if"]
    keep = (ROOT / "src/terraform/artifact_registry.tf").read_text()
    assert re.search(r'tag_prefixes = \["pinned"', keep)  # pinned-ingest-* is kept


APP = "us-central1-docker.pkg.dev/p/registry-coffee/app"
INGEST = "us-central1-docker.pkg.dev/p/registry-coffee/ingest"
D = "a" * 64


@pytest.mark.parametrize(
    "tfvars, describe, rc, added",
    [
        (f'ingest_image = "{INGEST}@sha256:{D}"\n', "missing", 0, True),  # no tag yet: add it
        (f'ingest_image = "{INGEST}@sha256:{D}"\n', "same", 0, False),  # already there: nothing to do
        (
            f'ingest_image = "{INGEST}@sha256:{D}"\n',
            "other",
            1,
            False,
        ),  # on another digest: a person moves it
        (f'ingest_image = "{INGEST}@sha256:{D}"\n', "denied", 1, False),  # any other error: never tag blind
        ("", "missing", 1, False),  # no pin: fail, don't skip quietly
        (f'ingest_image = "{INGEST}:latest"\n', "missing", 1, False),  # a tag, not a digest
        (f'ingest_image = "{APP}@sha256:{D}"\n', "missing", 1, False),  # another image name
        (f'ingest_image = "{INGEST}@sha256:{D[:-1]}"\n', "missing", 1, False),  # 63 hex
        (f'ingest_image = "{INGEST}@sha256:{D}"\n' * 2, "missing", 1, False),  # two pins
        (
            f'ingest_image = "{INGEST}@sha256:{D}"\n  ingest_image = "x"\n',
            "missing",
            1,
            False,
        ),  # an indented second
    ],
    ids=[
        "add",
        "same",
        "other",
        "denied",
        "no-pin",
        "tag",
        "app-image",
        "short",
        "doubled",
        "indented-second",
    ],
)
def test_keep_ingest_step_is_idempotent_and_fails_closed(tmp_path, tfvars, describe, rc, added):
    (tmp_path / "src/terraform").mkdir(parents=True)
    (tmp_path / "src/terraform/ci.tfvars").write_text(tfvars)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "gcloud.log"
    answers = {
        "missing": 'echo "ERROR: (gcloud.artifacts.docker.images.describe) Image not found." >&2; exit 1',
        "same": f"echo sha256:{D}",
        "other": "echo sha256:" + "b" * 64,
        "denied": 'echo "ERROR: PERMISSION_DENIED: artifactregistry.repositories.downloadArtifacts" >&2; exit 1',
    }
    (bindir / "gcloud").write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{log}"\n'
        'case "$*" in *"images describe"*) ' + answers[describe] + ' ;; *"tags add"*) exit 0 ;; esac\n'
    )
    (bindir / "gcloud").chmod(0o755)
    proc = subprocess.run(
        ["bash", "-e", "-c", _keep_ingest_step()["run"]],
        cwd=tmp_path,
        env={"PATH": f"{bindir}:/usr/bin:/bin", "IMAGE": APP},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == rc, proc.stdout + proc.stderr
    calls = log.read_text() if log.exists() else ""
    assert ("tags add" in calls) is added
    if added:
        assert f"tags add {INGEST}@sha256:{D} {INGEST}:pinned-ingest-{D[:12]}" in calls
    if rc and describe == "missing":  # a bad pin stops before any gcloud call
        assert calls == ""


@pytest.mark.parametrize("script", ["docs/ingestion/final-shell-run.sh", "scripts/tf_break_glass.sh"])
def test_the_owners_scripts_never_edit_tracked_files_and_check_modules_too(script):
    """Both refuse a checkout with local changes, so neither may leave one: the pin is printed for a PR, never written
    into ci.tfvars. Their ignored-file check covers the local modules Terraform loads as well as the roots."""
    code = (ROOT / script).read_text()
    assert not re.search(r"sed -i[^\n]*ci\.tfvars|>>?\s*\"?\$TF/ci\.tfvars", code)
    assert "(bootstrap/|modules/[^/]+/)?" in code
