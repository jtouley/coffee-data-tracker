"""Add many roasters at once: a list with one roaster a line, from the "Add several roasters" form or a file."""

from __future__ import annotations

import csv
from dataclasses import dataclass

from . import discover, registry
from .lake import Lake

LINE = "website, name, state, city"
# After this long no more sites are asked. A roaster not asked is still added, and the weekly probe asks it.
PROBE_BUDGET_S = 15 * 60.0


class ListError(ValueError):
    """The list has lines that can't be used. Nothing is added until every line can be."""


@dataclass(frozen=True)
class Entry:
    roaster_id: str
    name: str
    state: str
    city: str = ""


def parse(text: str) -> list[Entry]:
    """The list's roasters, one a line: website, name, state and, if known, city. A name with a comma goes in quotes.
    Blank lines are skipped. Raises ListError naming every line that can't be used."""
    out: dict[str, Entry] = {}
    lines: dict[str, int] = {}
    bad: list[str] = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            e = _entry(line.strip())
            if e.roaster_id in out:
                raise ValueError(f"{e.roaster_id} is already on line {lines[e.roaster_id]}")
        except ValueError as err:
            bad.append(f"line {n}: {err}")
            continue
        out[e.roaster_id], lines[e.roaster_id] = e, n
    if bad:
        raise ListError("; ".join(bad))  # one line: the form's reply shows only the last lines of an error
    if not out:
        raise ListError("the list is empty")
    return list(out.values())


def _entry(line: str) -> Entry:
    """One line's roaster. Raises ValueError saying what is wrong with it."""
    fields = [f.strip() for f in next(csv.reader([line], skipinitialspace=True))]
    if len(fields) not in (3, 4):
        raise ValueError(f"expected {LINE} (a name with a comma goes in quotes)")
    website, name, state, city = (*fields, "")[:4]
    domain = registry.normalize_domain(website)
    if not registry.is_storefront_host(domain):
        raise ValueError(f"not a roaster website: {website!r}")
    if not name:
        raise ValueError("the name is missing")
    code = discover.state_code(state)
    if not code:
        raise ValueError("the state is missing")
    return Entry(domain, name, code, city)


def skipped(lake: Lake, ids: list[str]) -> dict[str, str]:
    """Of these roasters, the ones not to add, with the reason: opted out, flagged not a roaster by the owner, or in
    the registry already. One the registry knows only from OpenStreetMap isn't skipped: such a roaster is never
    published (dbt's is_publishable), and adding it gives it a source of its own."""
    opted_out = {r["roaster_id"] for r in registry.load_seed() if r["opted_out"] == "true"}
    sources: dict[str, set[str]] = {}
    for r in registry.load_seed():
        sources.setdefault(r["roaster_id"], set()).update(r["sources"].split("+"))
    rows = lake.connect().execute(
        f"select roaster_id, source, opted_out from {lake.scan('registry')} where roaster_id is not null"
    )
    for rid, source, out in rows.fetchall():
        sources.setdefault(rid, set()).add(source or "")
        if out:
            opted_out.add(rid)
    flagged, not_roasters = registry.source_flags(lake)
    why = {}
    for rid in ids:
        if rid in opted_out:
            why[rid] = "opted out"
        elif rid in not_roasters:
            why[rid] = "marked not a roaster in the admin"
        elif rid in flagged or sources.get(rid, set()) - {"osm", ""}:
            why[rid] = "already in the registry"
    return why


def report(entries: list[Entry], why: dict[str, str], probes: dict[str, dict] | None) -> str:
    """What happened to each roaster, as Markdown. probes: None for a dry run."""
    n = len(entries) - len(why)
    head = f"{'Would add' if probes is None else 'Added'} {n} of {len(entries)} roasters."
    if probes is None:
        head += " Nothing was written, and no site was asked."
    elif n:
        head += " The next weekly run reads their catalogs."
    lines = [head, "", "| Roaster | Website | Result |", "|---|---|---|"]
    for e in entries:
        if e.roaster_id in why:
            result = f"not added: {why[e.roaster_id]}"
        elif probes is None:
            result = "would be added"
        elif (p := probes.get(e.roaster_id)) is None:
            result = "added; its site wasn't asked yet, so the weekly probe asks it"
        else:
            result = f"added; probe `{p['status']}`, platform `{p['platform'] or 'unknown'}`"
        lines.append(f"| {e.name.replace('|', '/')} | `{e.roaster_id}` | {result} |")
    return "\n".join(lines)
