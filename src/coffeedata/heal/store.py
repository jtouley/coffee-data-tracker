"""The healer's state: incidents, the raw events, attempt reports and guides, in one directory outside the
repository (COFFEEDATA_HEAL_STATE, default ~/.local/state/coffeedata-heal/<repo>). Agent state never goes in git
(CLAUDE.md, "Keep the repo clean")."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .events import Event, now

CLOSED = ("resolved", "merged")


@dataclass
class Incident:
    id: str
    fingerprint: str
    normalized: str
    message: str
    source: str
    repro: str
    action: str = "fix"  # fix, monitor or human (the policy's)
    why: str = ""
    status: str = "new"  # new, monitor, human, investigating, shipped, rejected, failed, not-reproduced, ...
    fingerprints: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    count: int = 1
    first_seen: str = field(default_factory=now)
    last_seen: str = field(default_factory=now)
    storm: bool = False
    merged_into: str | None = None
    attempts: list[str] = field(default_factory=list)  # report files
    branch: str | None = None

    @property
    def open(self) -> bool:
        return self.status not in CLOSED

    def add(self, event: Event) -> None:
        self.count += 1
        self.last_seen = event.ts
        if event.fingerprint not in self.fingerprints:
            self.fingerprints.append(event.fingerprint)
        self.files.extend(f for f in event.files if f not in self.files)


def default_dir(repo: Path) -> Path:
    if env := os.environ.get("COFFEEDATA_HEAL_STATE"):
        return Path(env)
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "coffeedata-heal" / repo.resolve().name


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        for sub in ("guides", "reports", "sandboxes"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        self._path = root / "incidents.json"
        raw = json.loads(self._path.read_text()) if self._path.exists() else []
        self.incidents: dict[str, Incident] = {d["id"]: Incident(**d) for d in raw}

    @property
    def guides(self) -> Path:
        return self.root / "guides"

    @property
    def sandboxes(self) -> Path:
        return self.root / "sandboxes"

    def save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(i) for i in self.incidents.values()], indent=1))
        tmp.replace(self._path)

    def log_event(self, event: Event, incident_id: str, how: str) -> None:
        with (self.root / "events.jsonl").open("a") as f:
            f.write(json.dumps(event.to_dict() | {"incident": incident_id, "how": how}) + "\n")

    def new_id(self) -> str:
        return f"inc-{len(self.incidents) + 1:04d}"

    def open_incidents(self) -> list[Incident]:
        return [i for i in self.incidents.values() if i.open]

    def get(self, incident_id: str) -> Incident:
        if incident_id not in self.incidents:
            raise KeyError(f"no incident {incident_id} in {self.root}")
        return self.incidents[incident_id]

    def write_report(self, incident: Incident, report: dict[str, Any]) -> Path:
        path = self.root / "reports" / f"{incident.id}-{len(incident.attempts) + 1}.json"
        path.write_text(json.dumps(report, indent=1, default=str))
        incident.attempts.append(str(path))
        return path
