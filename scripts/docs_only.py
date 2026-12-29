"""Whether a pull request changes only docs that nothing reads, so that CI can skip its tests (ci.yml).

    python3 -I scripts/docs_only.py BASE HEAD    # prints docs_only=true or docs_only=false

CI runs the base branch's copy of this file, so a change to the rule counts once it is merged.

True when every changed file is Markdown at the top of the repo, under docs/ or under runbook/, was added or edited in
place, and isn't in READ. Anything else is false and runs every test: code, a deleted or renamed doc (a test may look
for it), a symlink, the Markdown a prompt, an evaluation, the app or the image is made of, and an empty diff.

READ lists the docs that a test, build, generator or job opens. tests/conftest.py keeps it complete: a test that opens
a doc missing from it fails. The few tests that open every tracked file have the `every_file` marker, and CI runs those
on a docs-only pull request too.
"""

import re
import subprocess
import sys

DOC = re.compile(r"(?:(?:docs|runbook)/(?:[^/]+/)*)?[^/]+\.md")
READ = frozenset(
    {
        "README.md",
        "SECURITY.md",
        "docs/ARCHITECTURE.md",
        "docs/DATASET_CARD.md",
        "docs/ERD-internal.md",
        "docs/ERD.md",
        "docs/PUBLIC_DATASET_CARD.md",
        "docs/USAGE.md",
        "docs/admin/README.md",
        "docs/app/RUNNING.md",
        "docs/ingestion/RUNBOOK.md",
    }
)
REGULAR = {"100644", "000000"}  # git's modes for a plain file and, on an added file's old side, no file


def is_unread_doc(path: str) -> bool:
    return DOC.fullmatch(path) is not None and path not in READ


def docs_only(raw: str) -> bool:
    """`raw` is `git diff --raw -z --no-renames`: `:<old mode> <new mode> <old> <new> <status>`, then the path."""
    fields = raw.split("\0")[:-1]
    changes = list(zip(fields[::2], fields[1::2], strict=True))
    return bool(changes) and all(_is_doc_edit(meta, path) for meta, path in changes)


def _is_doc_edit(meta: str, path: str) -> bool:
    old_mode, new_mode, _, _, status = meta.removeprefix(":").split(" ")
    return status in {"A", "M"} and {old_mode, new_mode} <= REGULAR and is_unread_doc(path)


def main(base: str, head: str) -> None:
    diff = ["git", "diff", "--raw", "-z", "--no-renames", base, head]
    raw = subprocess.run(diff, capture_output=True, text=True, check=True).stdout
    print(f"docs_only={str(docs_only(raw)).lower()}")


if __name__ == "__main__":
    main(*sys.argv[1:])
