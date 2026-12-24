#!/usr/bin/env python3
"""Does the image the weekly jobs run hold every pipeline change on main? (.github/workflows/ingest-pin.yml, #336)

    python3 -I scripts/ingest_pin.py digest [CI_TFVARS]          # the pinned image's sha256 digest
    python3 -I scripts/ingest_pin.py commit ATTESTATIONS.json DIGEST REPO
                                                                 # the commit it was built from, out of GitHub's
                                                                 # attestations for that digest
    python3 -I scripts/ingest_pin.py check COMMIT REPO OUT.md    # prints `current`, or `stale` and writes the issue's
                                                                 # body to OUT.md; reads the checkout's history

The jobs run the digest `ingest_image` pins in src/terraform/ci.tfvars, so a merged change reaches them only when a
pull request moves the pin and Terraform is applied (docs/ingestion/RUNBOOK.md section 1). The commit comes from the
image's provenance, never from the comment beside the pin. Anything that can't be read or doesn't match exits 2 with
nothing on stdout: an unknown pin is never reported as current. It changes nothing.

Standard library only.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
from pathlib import Path

CI_TFVARS = "src/terraform/ci.tfvars"
PIN = re.compile(r'^ingest_image *= *"[a-z0-9./-]+/ingest@(sha256:[0-9a-f]{64})"$', re.M)
ASSIGNED = re.compile(r"^\s*ingest_image\s*=", re.M)
SHA = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
WORKFLOW, REF = ".github/workflows/deploy.yml", "refs/heads/main"
# What ingest.Dockerfile copies in and the jobs run. Not README.md (package metadata), nor the site's templates:
# site.yml renders those from main, never from this image.
INPUTS = [
    "ingest.Dockerfile",
    "ingest.Dockerfile.dockerignore",
    "pyproject.toml",
    "uv.lock",
    "src",
    "config",
    "dbt",
    "contracts",
    ":(exclude)src/terraform",
    ":(exclude)src/coffeedata/templates",
]
MARKER = "<!-- stale-ingest-pin -->"
MAX_LISTED = 50


class Unreadable(Exception):
    pass


def pinned_digest(tfvars: str) -> str:
    pins = PIN.findall(tfvars)
    if len(pins) != 1 or len(ASSIGNED.findall(tfvars)) != 1:
        raise Unreadable("ci.tfvars must pin ingest_image once, as <repository>/ingest@sha256:<64 hex>")
    return pins[0]


def _statement(attestation: dict) -> dict:
    return json.loads(base64.b64decode(attestation["bundle"]["dsseEnvelope"]["payload"]))


def _source(statement: dict, digest: str, repo: str) -> str | None:
    """The commit this statement says `digest` was built from, or None if it isn't deploy.yml's on main."""
    build = statement["predicate"]["buildDefinition"]
    url = f"https://github.com/{repo}"
    subjects = {f"sha256:{s['digest'].get('sha256')}" for s in statement["subject"]}
    if digest not in subjects or build["externalParameters"]["workflow"] != {
        "ref": REF,
        "repository": url,
        "path": WORKFLOW,
    }:
        return None
    commits = [
        d["digest"]["gitCommit"]
        for d in build["resolvedDependencies"]
        if d["uri"] == f"git+{url}@{REF}" and SHA.fullmatch(d["digest"].get("gitCommit", ""))
    ]
    return commits[0] if len(commits) == 1 else None


def built_from(doc: dict, digest: str, repo: str) -> str:
    try:
        found = {_source(_statement(a), digest, repo) for a in doc["attestations"]} - {None}
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise Unreadable(f"the image's attestations can't be read ({type(e).__name__})") from e
    if len(found) != 1:
        raise Unreadable(
            f"{len(found)} source commits in the image's provenance from {WORKFLOW} on main, not 1"
        )
    return found.pop()


def _git(*args: str, cwd: Path | None = None) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd)
    if done.returncode:
        raise Unreadable(
            f"git {args[0]} failed: is the whole history checked out, and the image built from main?"
        )
    return done.stdout


def missing(commit: str, cwd: Path | None = None) -> list[tuple[str, str, str]]:
    """The (sha, date, subject) of each commit on HEAD, not in `commit`, that changed what the image runs."""
    if not SHA.fullmatch(commit):
        raise Unreadable("not a full commit sha")
    _git("merge-base", "--is-ancestor", commit, "HEAD", cwd=cwd)
    out = _git("log", "--format=%H%x09%cs%x09%s", f"{commit}..HEAD", "--", *INPUTS, cwd=cwd)
    return [tuple(line.split("\t", 2)) for line in out.splitlines()]


def _plain(subject: str) -> str:
    """A commit subject as inert text: no code span, link, mention or HTML can start in it."""
    return re.sub(r"([\\`*_\[\]<>|~])", r"\\\1", subject).replace("@", "@\u200b")


def issue_body(commit: str, changes: list[tuple[str, str, str]], repo: str) -> str:
    url = f"https://github.com/{repo}"
    n = len(changes)
    lines = [
        MARKER,
        f"The weekly jobs run an image built from [`{commit[:8]}`]({url}/commit/{commit}). "
        f"{n} later commit{'s' if n != 1 else ''} on main changed what that image runs, and the weekly build "
        "doesn't have them:",
        "",
        *(
            f"- [`{sha[:8]}`]({url}/commit/{sha}) {day} {_plain(title)}"
            for sha, day, title in changes[:MAX_LISTED]
        ),
        *([f"- and {n - MAX_LISTED} more"] if n > MAX_LISTED else []),
        "",
        "**To ship them**",
        f"1. Open a pull request that moves `ingest_image` in `{CI_TFVARS}` to the image built from main "
        "(docs/ingestion/RUNBOOK.md, section 1), after a full build of that commit passes on the latest lake.",
        "2. Merge it, then approve the `terraform-apply` run soon after its plan appears.",
        "",
        "The apply refuses to run from Sunday 23:00 UTC until Wednesday, so a change meant for the next weekly "
        "build has to be applied before then.",
        "",
        "This issue is updated by `ingest-pin.yml` and closes itself when the pin catches up.",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    try:
        match argv:
            case ["digest", *rest] if len(rest) <= 1:
                print(pinned_digest(Path(rest[0] if rest else CI_TFVARS).read_text()))
            case ["commit", path, digest, repo] if REPO.fullmatch(repo):
                print(built_from(json.loads(Path(path).read_text()), digest, repo))
            case ["check", commit, repo, out] if REPO.fullmatch(repo):
                if changes := missing(commit):
                    Path(out).write_text(issue_body(commit, changes, repo))
                print("stale" if changes else "current")
            case _:
                print(__doc__, file=sys.stderr)
                return 2
    except (Unreadable, OSError, ValueError) as e:
        print(f"ingest-pin: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
