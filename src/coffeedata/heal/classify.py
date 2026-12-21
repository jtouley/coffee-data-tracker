"""An event -> an incident, then the policy for a new incident.

1. The exact fingerprint of an open incident: the event joins it (we're already on it).
2. A close match (rapidfuzz, a fast "system 1"): at or above `join` it joins, below `new` it doesn't.
3. In between, the tiebreaker (one small LLM call, when configured) decides; without one it opens a new incident.
4. An error storm: when one source opens `storm_fingerprints` distinct incidents within `storm_window_s`, they are
   funnelled into one storm incident (likely one shared cause, such as an expired credential), and later new errors
   from that source join it while it is open. A storm goes to a person first (classify.storm_action).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from rapidfuzz import fuzz

from .events import Event, pytest_command
from .store import Incident, Store

Tiebreak = Callable[[str, str], bool | None]
STORM_WHY = "an error storm: many different errors at once usually share one cause"


def policy(cfg: dict[str, Any], message: str) -> tuple[str, str]:
    """The first policy rule whose pattern matches the message: (action, why)."""
    for rule in cfg.get("policy", []):
        if re.search(rule["pattern"], message, re.I):
            return rule["action"], rule.get("why", "")
    return "human", "no policy rule matched"


def _status_for(action: str) -> str:
    return {"fix": "new", "monitor": "monitor"}.get(action, "human")


def _best_match(store: Store, event: Event) -> tuple[Incident | None, float]:
    best, score = None, 0.0
    for inc in store.open_incidents():
        if inc.source != event.source or inc.merged_into:
            continue
        s = fuzz.token_set_ratio(event.normalized, inc.normalized)
        if s > score:
            best, score = inc, s
    return best, score


def _exact(store: Store, event: Event) -> Incident | None:
    fp = event.fingerprint
    return next((i for i in store.open_incidents() if fp in i.fingerprints and not i.merged_into), None)


def _open_storm(store: Store, source: str) -> Incident | None:
    return next((i for i in store.open_incidents() if i.storm and i.source == source), None)


def _recent_new(store: Store, event: Event, window_s: int) -> list[Incident]:
    since = datetime.fromisoformat(event.ts) - timedelta(seconds=window_s)
    return [
        i
        for i in store.open_incidents()
        if i.source == event.source
        and not i.storm
        and not i.merged_into
        and datetime.fromisoformat(i.first_seen) >= since
    ]


def _new_incident(store: Store, cfg: dict[str, Any], event: Event) -> Incident:
    action, why = policy(cfg, event.message)
    inc = Incident(
        id=store.new_id(),
        fingerprint=event.fingerprint,
        normalized=event.normalized,
        message=event.message,
        source=event.source,
        repro=event.command,
        action=action,
        why=why,
        status=_status_for(action),
        fingerprints=[event.fingerprint],
        files=list(event.files),
        first_seen=event.ts,
        last_seen=event.ts,
    )
    store.incidents[inc.id] = inc
    return inc


def _test_file(command: str) -> str | None:
    """The test file of a command that runs one pytest node (events.pytest_command), else None."""
    argv = shlex.split(command)
    if len(argv) < 2 or "::" not in argv[-1] or not any(a.endswith("pytest") for a in argv):
        return None
    return argv[-1].split("::")[0]


def _storm_policy(cfg: dict[str, Any], members: list[Incident], event: Event) -> tuple[str, str, str]:
    """(action, why, repro) for a new storm. Failures of one test file at once almost always share one cause in
    the code, so they are investigated together by running the file; any other storm goes to storm_action."""
    files = {_test_file(c) for c in [*(m.repro for m in members), event.command]}
    if len(files) == 1 and (file := files.pop()):
        return (
            "fix",
            f"{STORM_WHY}: {len(members) + 1} failures in {file}",
            pytest_command(event.command, file),
        )
    return cfg.get("classify", {}).get("storm_action", "human"), STORM_WHY, event.command


def _start_storm(store: Store, cfg: dict[str, Any], event: Event, members: list[Incident]) -> Incident:
    storm = _new_incident(store, cfg, event)
    storm.storm = True
    action, why, storm.repro = _storm_policy(cfg, members, event)
    storm.action, storm.why, storm.status = action, why, _status_for(action)
    storm.normalized = f"storm in {event.source}: " + storm.normalized
    for m in members:
        m.status, m.merged_into = "merged", storm.id
        storm.count += m.count
        storm.fingerprints.extend(m.fingerprints)
        storm.files.extend(f for f in m.files if f not in storm.files)
    return storm


def _similar(
    store: Store, cfg: dict[str, Any], event: Event, tiebreak: Tiebreak | None
) -> tuple[Incident | None, str]:
    c = cfg.get("classify", {})
    best, score = _best_match(store, event)
    if best is None or score < c.get("new", 70):
        return None, ""
    if score >= c.get("join", 92):
        return best, "similar"
    if tiebreak is not None and tiebreak(event.normalized, best.normalized):
        return best, "tiebreak"
    return None, ""


def assign(
    store: Store, cfg: dict[str, Any], event: Event, tiebreak: Tiebreak | None = None
) -> tuple[Incident, str]:
    """The incident the event belongs to, and how it was decided: exact, similar, tiebreak, storm or new."""
    if inc := _exact(store, event):
        inc.add(event)
        return inc, "exact"
    inc, how = _similar(store, cfg, event, tiebreak)
    if inc is not None:
        inc.add(event)
        return inc, how
    if storm := _open_storm(store, event.source):
        storm.add(event)
        return storm, "storm"
    c = cfg.get("classify", {})
    recent = _recent_new(store, event, c.get("storm_window_s", 600))
    if len(recent) + 1 >= c.get("storm_fingerprints", 5):
        return _start_storm(store, cfg, event, recent), "storm"
    return _new_incident(store, cfg, event), "new"
