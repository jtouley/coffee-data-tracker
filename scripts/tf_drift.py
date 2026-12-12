#!/usr/bin/env python3
"""The weekly drift check of the main root (terraform-apply.yml's `drift` job): is there drift, and the issue's body.

    python3 -I scripts/tf_drift.py verdict RC [PLAN.json]   # RC is `terraform plan -detailed-exitcode`'s exit code.
                                                             # Prints `none`, `revision-only` (no drift: a deploy's
                                                             # revision name alone) or `drift`, exit 0; RC 1 (or any
                                                             # other code) prints nothing, exit 1; a plan that can't
                                                             # be read, exit 2
    python3 -I scripts/tf_drift.py issue PLAN.json RUN_URL SHA   # the drift issue's body: fixed text and the guard's
                                                                 # rendered change list; exit 0, or 2 if unreadable

Only fixed text, the run's URL and commit (checked against their shapes) and `tf_plan_guard.py render`'s output are
printed: addresses and attribute names, as the PR plan comments already publish. Never a value. Drift is never applied
here; the fix is a PR, or the normal `terraform-apply` run after reading its plan.

Standard library only; loads scripts/tf_plan_guard.py from beside this file (`-I` leaves the script's folder off
sys.path).
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "tf_plan_guard", Path(__file__).resolve().parent / "tf_plan_guard.py"
)
guard = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("tf_plan_guard", guard)
_spec.loader.exec_module(guard)

NO_CHANGES, ERROR, CHANGES = 0, 1, 2  # terraform plan -detailed-exitcode
MARKER = "<!-- terraform-drift -->"
MAX_BODY = 60000  # GitHub's issue body limit is 65536 characters
RUN_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+")
SHA = re.compile(r"[0-9a-f]{40}")
HEADER = [
    MARKER,
    "## Terraform drift on main",
    "",
    "The weekly drift check planned `main` as the read-only plan account and found changes: what is in GCP differs",
    "from what `main` declares. Either something changed outside Terraform (a console edit, a `gcloud` command), or",
    "`main` holds a Terraform change that hasn't been applied yet. Nothing was applied: this check never applies.",
    "",
    '**How to respond** (docs/app/RUNNING.md, "Drift alerts"): read the list below. To keep what `main` declares,',
    "run `terraform-apply` from main and read its plan before approving. To keep what is in GCP, change",
    "`src/terraform/` to match in a PR. Never fix it by hand. The issue closes itself on the first check with no drift.",
    "",
]
# The issue and the run's summary hold the same cut list: nothing here has the rest.
CUT = (
    "(Cut short: {n} more lines are not shown, here or in the run's summary; this list is all the drift check keeps."
    " For every change, run `terraform-apply` from main and read its plan's summary (reject it if you won't apply it),"
    " or read the plan comment on the pull request that made the change.)"
)
UNSCRUBBABLE = [
    "### Changes",
    "",
    "Not shown: the change list couldn't be scrubbed (an address outside Terraform's plain syntax, or one holding a",
    "value from the plan). Run `terraform-apply` from main and read its plan's summary.",
]


def is_drift(plan) -> bool:
    """The one place the drift check decides whether a plan with changes is drift: tf_plan_guard.material, the rule
    terraform-apply's plan job uses for "nothing to approve". A deploy's `template.revision -> null` alone, on the app
    or admin service, is not drift; anything more is, the revision riding along in the list."""
    return guard.material(plan)


def verdict(rc: int, plan_text: str | None) -> str | None:
    """`none`, `revision-only` (changes, but none is drift), `drift`, or None when the plan failed (RC 1, or a code
    Terraform doesn't use)."""
    if rc == NO_CHANGES:
        return "none"
    if rc != CHANGES:
        return None
    if plan_text is None:
        raise guard.Unreadable("exit code 2 needs the plan")
    return "drift" if is_drift(guard.load(plan_text)) else "revision-only"


def issue_body(plan_text: str, run_url: str, sha: str) -> str:
    if not RUN_URL.fullmatch(run_url) or not SHA.fullmatch(sha):
        raise guard.Unreadable("the run URL or commit has the wrong shape")
    plan = guard.load(plan_text)
    try:
        changes = guard.render(plan).splitlines()
    except guard.Unreadable:
        changes = UNSCRUBBABLE
    lines = [*HEADER, f"Run: {run_url} (commit `{sha[:12]}`)", "", *changes]
    out, size = [], 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > MAX_BODY:
            out += ["", CUT.format(n=len(lines) - i)]
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out) + "\n"


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["verdict"] and len(argv) in (2, 3) and re.fullmatch(r"[0-9]{1,3}", argv[1]):
            v = verdict(int(argv[1]), _read(argv[2]) if len(argv) == 3 and int(argv[1]) == CHANGES else None)
            if v is None:
                return 1
            print(v)
            return 0
        if argv[:1] == ["issue"] and len(argv) == 4:
            sys.stdout.write(issue_body(_read(argv[1]), argv[2], argv[3]))
            return 0
    except (OSError, guard.Unreadable) as e:
        reason = e if isinstance(e, guard.Unreadable) else "cannot read the plan file"
        print(f"tf_drift: refusing: {reason}", file=sys.stderr)
        return 2
    except Exception:  # fixed text, never the input
        print("tf_drift: refusing: the plan has a shape the drift check doesn't understand", file=sys.stderr)
        return 2
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
