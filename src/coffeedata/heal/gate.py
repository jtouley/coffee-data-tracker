"""The deterministic gate and the isolation check over a fix's diff. No model is asked: these are the firm rules a
fix can't argue its way past (forbidden paths, forbidden added lines, deleted tests, size, scope)."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

_TEST_DEF = re.compile(r"^\s*(async\s+)?def test_\w+")


@dataclass
class FileDiff:
    path: str
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    deleted: bool = False


@dataclass
class Finding:
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"{self.rule}: {self.detail}"


def parse_diff(diff: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            cur = FileDiff(line.split(" b/", 1)[-1])
            files.append(cur)
        elif cur is None or line.startswith(("+++", "---")):
            continue
        elif line.startswith("deleted file mode"):
            cur.deleted = True
        elif line.startswith("+"):
            cur.added.append(line[1:])
        elif line.startswith("-"):
            cur.removed.append(line[1:])
    return files


def _forbidden_paths(files: list[FileDiff], patterns: list[str]) -> list[Finding]:
    return [
        Finding("forbidden-path", f"{f.path} matches {p}")
        for f in files
        for p in patterns
        if fnmatch.fnmatch(f.path, p)
    ]


def _forbidden_lines(files: list[FileDiff], rules: list[dict[str, str]]) -> list[Finding]:
    out = []
    for rule in rules:
        rx = re.compile(rule["pattern"], re.I)
        out += [
            Finding("forbidden-line", f"{f.path}: {rule['why']}")
            for f in files
            if any(rx.search(x) for x in f.added)
        ]
    return out


def _deleted_tests(files: list[FileDiff]) -> list[Finding]:
    out = []
    for f in files:
        if not PurePosixPath(f.path).name.startswith("test_"):
            continue
        if f.deleted:
            out.append(Finding("deleted-test", f"{f.path} deleted"))
            continue
        gone = {m.group(0).strip() for x in f.removed if (m := _TEST_DEF.match(x))}
        kept = {m.group(0).strip() for x in f.added if (m := _TEST_DEF.match(x))}
        out += [Finding("deleted-test", f"{f.path}: {d}") for d in sorted(gone - kept)]
    return out


def _size(files: list[FileDiff], g: dict[str, Any]) -> list[Finding]:
    out = []
    if not files:
        out.append(Finding("empty", "the fix changed nothing"))
    if len(files) > g.get("max_files", 5):
        out.append(Finding("too-many-files", f"{len(files)} files > {g.get('max_files', 5)}"))
    lines = sum(len(f.added) + len(f.removed) for f in files)
    if lines > g.get("max_changed_lines", 200):
        out.append(Finding("too-large", f"{lines} changed lines > {g.get('max_changed_lines', 200)}"))
    return out


def _related_stems(named: set[str]) -> set[str]:
    """The modules a named test exercises by this repository's convention: tests/test_bag_weight.py ->
    bag_weight (and test_bag_weight_accuracy.py -> bag_weight_accuracy, bag_weight)."""
    stems = set()
    for m in named:
        name = PurePosixPath(m).stem
        if name.startswith("test_"):
            stem = name.removeprefix("test_")
            stems |= {stem, *(stem.rsplit("_", k)[0] for k in (1, 2) if stem.count("_") >= k)}
    return stems


def isolation(files: list[FileDiff], mentioned: list[str]) -> list[Finding]:
    """Every changed file is one the failure named, a test, the module a named test is for, or beside a file the
    failure named. Agents like to make small changes everywhere; a fix stays on its problem. With nothing named,
    only the size limits apply."""
    if not mentioned:
        return []
    named = {_rel(m) for m in mentioned}
    dirs = {str(PurePosixPath(m).parent) for m in named if not PurePosixPath(m).name.startswith("test_")}
    stems = _related_stems(named)
    out = []
    for f in files:
        p = PurePosixPath(f.path)
        related = (
            f.path in named
            or p.name.startswith("test_")
            or p.parts[0] == "tests"
            or str(p.parent) in dirs
            or p.stem in stems
            or any(f.path.endswith("/" + m) or m.endswith("/" + f.path) for m in named)
        )
        if not related:
            out.append(Finding("not-isolated", f"{f.path} is outside the failure's files"))
    return out


def _rel(path: str) -> str:
    """A path as the repository names it: an absolute path keeps its part from src/, tests/, admin/, app/ or dbt/."""
    parts = PurePosixPath(path).parts
    for root in ("src", "tests", "admin", "app", "dbt", "scripts"):
        if root in parts:
            return str(PurePosixPath(*parts[parts.index(root) :]))
    return path


def check(diff: str, cfg: dict[str, Any], mentioned: list[str]) -> list[Finding]:
    """Every finding against the diff; an empty list passes."""
    g = cfg.get("gate", {})
    files = parse_diff(diff)
    return (
        _size(files, g)
        + _forbidden_paths(files, g.get("forbidden_paths", []))
        + _forbidden_lines(files, g.get("forbidden_lines", []))
        + _deleted_tests(files)
        + isolation(files, mentioned)
    )


def changed_paths(diff: str) -> list[str]:
    return [f.path for f in parse_diff(diff) if not f.deleted]
