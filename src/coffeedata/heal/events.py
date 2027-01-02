"""Error events from a failed command's output, and the normalized form and fingerprint that group them.

normalize() strips what differs between two runs of the same failure (ids, hashes, numbers, timestamps, URLs and
absolute path prefixes), so the same error has the same fingerprint wherever and whenever it happened.
"""

from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUBS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?\b"), "<ts>"),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}(\.\d+)?\b"), "<ts>"),
    (re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,}\b", re.I), "<hex>"),
    (re.compile(r"\b0x[0-9a-f]+\b", re.I), "<hex>"),
    (re.compile(r"\w+://[^\s'\"<>)]+"), "<url>"),
    (re.compile(r"(?<![\w.])/(?:[\w.@+-]+/)+([\w.@+-]+)"), r"\1"),  # an absolute path keeps its file name
    (re.compile(r"(?<![\w<])\d+(\.\d+)?(?![\w>])"), "<n>"),
    (re.compile(r"[ \t]+"), " "),
]
_PY_PATH = re.compile(
    r"""File "([^"]+\.py)", line \d+|(?<![\w/.])((?:[\w.-]+/)*[\w.-]+\.(?:py|sql|yml|yaml)):\d+"""
)
_PYTEST = re.compile(r"^(FAILED|ERROR) (\S.*)$")
_DBT = re.compile(
    r"^(?:\S+\s+)?(Failure in test|Error in (?:model|test|seed|snapshot)|Database Error in \w+) (\S+)"
)
_EXC = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt)\b.*)$")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def normalize(message: str) -> str:
    out = _ANSI.sub("", message).strip()
    for pattern, repl in _SUBS:
        out = pattern.sub(repl, out)
    return out.strip()


def fingerprint(normalized: str) -> str:
    return hashlib.sha1(normalized.encode()).hexdigest()[:12]


@dataclass
class Event:
    source: str  # which pipeline or command (a label)
    command: str  # the command that reproduces it
    message: str
    exit_code: int = 1
    ts: str = field(default_factory=now)
    files: list[str] = field(default_factory=list)

    @property
    def normalized(self) -> str:
        return normalize(self.message)

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.normalized)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"fingerprint": self.fingerprint}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Event:
        keys = ("source", "command", "message", "exit_code", "ts", "files")
        return cls(**{k: d[k] for k in keys if k in d})


def mentioned_files(text: str) -> list[str]:
    """Repository-relative-looking source files a traceback or a failure line names, in order, once each."""
    seen: dict[str, None] = {}
    for m in _PY_PATH.finditer(text):
        path = m.group(1) or m.group(2)
        if "site-packages" in path or path.startswith("<"):
            continue
        seen.setdefault(path, None)
    return list(seen)


def pytest_command(command: str, node: str) -> str:
    """The command that runs one pytest node: everything up to `pytest` in the original, then the node."""
    argv = shlex.split(command)
    cut = next((i for i, a in enumerate(argv) if a.endswith("pytest")), None)
    prefix = argv[: cut + 1] if cut is not None else ["uv", "run", "pytest"]
    return shlex.join([*prefix, "-q", node])


def split_node(rest: str) -> tuple[str, str]:
    """A short-summary line's node id and reason. A parametrized id's brackets may hold spaces and " - "
    (`test_x[12oz - 3 Pack]`), so the id runs to its closing bracket, then to the next space."""
    depth = 0
    for i, ch in enumerate(rest):
        depth += {"[": 1, "]": -1}.get(ch, 0)
        if ch == " " and depth == 0:
            return rest[:i], rest[i:].removeprefix(" - ").strip()
    return rest, ""


def _pytest_events(source: str, command: str, lines: list[str], files: list[str]) -> list[Event]:
    out = []
    for line in lines:
        if m := _PYTEST.match(line.strip()):
            node, reason = split_node(m.group(2))
            reason = reason or m.group(1)
            node_file = node.split("::")[0]
            out.append(
                Event(source, pytest_command(command, node), f"{node}: {reason}", files=[node_file, *files])
            )
    return out


def _dbt_events(source: str, command: str, lines: list[str], files: list[str]) -> list[Event]:
    out = []
    for line in lines:
        if m := _DBT.search(_ANSI.sub("", line)):
            out.append(Event(source, command, f"dbt {m.group(1).lower()} {m.group(2)}", files=files))
    return out


def _traceback_event(source: str, command: str, lines: list[str], files: list[str]) -> list[Event]:
    for line in reversed(lines):
        if m := _EXC.match(line.strip()):
            return [Event(source, command, m.group(1), files=files)]
    return []


def parse_output(source: str, command: str, exit_code: int, output: str) -> list[Event]:
    """The error events in a command's output: one per failed pytest node or dbt node, else the last exception,
    else (a non-zero exit) its last lines. A zero exit with none of these has no events."""
    lines = output.splitlines()
    files = mentioned_files(output)
    for parse in (_pytest_events, _dbt_events):
        if events := parse(source, command, lines, files):
            return events
    if exit_code == 0:
        return []
    if events := _traceback_event(source, command, lines, files):
        return events
    tail = " | ".join(x.strip() for x in lines if x.strip())[-400:] or f"exit code {exit_code}"
    return [Event(source, command, tail, exit_code=exit_code, files=files)]
