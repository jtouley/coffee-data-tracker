"""Keeps scripts/docs_only.py's READ list complete: a test that opens a doc which isn't on it fails, because CI would
skip that test on a pull request that changes the doc.

It sees files opened by Python in the test's own process, at import and in fixtures too. It doesn't see a program the
test starts, a file DuckDB reads itself, or a test that only lists files or checks that one exists (which is why a
deleted or renamed doc runs everything). A push to main still runs every test."""

import os
import sys

from scripts.docs_only import is_unread_doc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_allowed = False
_installed = False


def allow(yes: bool) -> None:
    """For a test marked `every_file`, which CI runs whatever changed."""
    global _allowed
    _allowed = yes


def _on_open(event: str, args: tuple) -> None:
    if event != "open" or _allowed or not isinstance(args[0], str | bytes):
        return
    path = os.fsdecode(args[0])
    if not path.endswith(".md"):
        return
    doc = os.path.relpath(os.path.abspath(path), ROOT)
    if is_unread_doc(doc):
        raise AssertionError(
            f"{doc} is opened by a test, so add it to READ in scripts/docs_only.py, or mark a test that opens every "
            "tracked file `every_file`"
        )


def install() -> None:
    """An audit hook can't be removed, so it goes in once per process."""
    global _installed
    if not _installed:
        sys.addaudithook(_on_open)
        _installed = True
