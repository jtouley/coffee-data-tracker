"""Add many roasters at once: a list with one roaster a line, from the "Add several roasters" form or a file."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field

from . import discover, registry
from .lake import Lake, retry_transient

LINE = "website, name, state, city"
# After this long no more sites are asked. A roaster not asked is still added, and the weekly probe asks it. Short,
# because the form's run holds the workflow's `lake` concurrency group, where GitHub keeps only one waiting run. At
# Shopify's pace (discover.probe's `paced`) that is at most about 150 roasters, at three requests each.
PROBE_BUDGET_S = 5 * 60.0
MAX_ROASTERS = 300  # so the reply's table fits in one GitHub comment
MAX_NAMED = 20  # the bad lines an error names, for the same reason
SHARED_HOSTS = tuple(r["host"] for r in registry._shared_hosts())
# Of those, the site builders that give each shop a subdomain: goneshop.bigcartel.com is one shop's address.
SITE_BUILDERS = (
    *(r["host"] for r in registry._shared_hosts() if r["kind"] == "platform"),
    *("square.site", "weebly.com", "wixsite.com", "godaddysites.com", "wordpress.com", "blogspot.com"),
)
HOSTNAME = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")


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
    Blank lines are skipped. Raises ListError naming the lines that can't be used."""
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
        more = f"; and {len(bad) - MAX_NAMED} more" if len(bad) > MAX_NAMED else ""
        # one line: the form's reply shows only the last lines of an error
        raise ListError("; ".join(bad[:MAX_NAMED]) + more)
    if not out:
        raise ListError("the list is empty")
    if len(out) > MAX_ROASTERS:
        raise ListError(f"{len(out)} roasters, and one list takes at most {MAX_ROASTERS}")
    return list(out.values())


def domain_of(website: str) -> str:
    """The website's roaster_id. Raises ValueError unless it is a plain hostname that can be a roaster's own store."""
    domain = registry.normalize_domain(website)
    if not HOSTNAME.fullmatch(domain) or not registry.is_storefront_host(domain):
        raise ValueError(f"not a roaster website: {website!r}")
    return domain


def _entry(line: str) -> Entry:
    """One line's roaster. Raises ValueError saying what is wrong with it."""
    fields = [f.strip() for f in next(csv.reader([line], skipinitialspace=True))]
    if len(fields) not in (3, 4):
        raise ValueError(f"expected {LINE} (a name with a comma goes in quotes)")
    website, name, state, city = (*fields, "")[:4]
    domain = domain_of(website)
    if not name:
        raise ValueError("the name is missing")
    # "Example, Co., OR" without quotes would read as Colorado; and dbt's gate refuses a city like "Kansas City MO"
    words = re.split(r"[\s,]+", city.replace(".", "").strip(" ,"))
    if words[-1].upper() in discover.US_STATES:
        raise ValueError(f"{city!r} has a state in the city's place (a name with a comma goes in quotes)")
    code = discover.state_code(state)
    if not code:
        raise ValueError("the state is missing")
    return Entry(domain, name, code, city)


@dataclass
class Known:
    """The roasters the registry has: the sources each came from, which opted out, and whose each other address is."""

    sources: dict[str, set[str]] = field(default_factory=dict)
    opted_out: set[str] = field(default_factory=set)
    owner: dict[str, set[str]] = field(
        default_factory=dict
    )  # a host a roaster's site resolved to -> roaster_ids
    answered: set[str] = field(default_factory=set)  # a probe found its shop, so the crawl can read it
    seen_at: dict[str, set[str]] = field(
        default_factory=dict
    )  # the hosts any probe, ok or not, was sent on to

    def add(self, rid: str, sources: set[str], opted_out: bool) -> None:
        self.sources.setdefault(rid, set()).update(sources - {""})
        if opted_out:
            self.opted_out.add(rid)

    def resolves(self, rid: str, host: str | None) -> None:
        key = registry.host_key(host or "")
        if key and key != rid and registry.is_storefront_host(key) and not _shared(key):
            self.owner.setdefault(key, set()).add(rid)

    def stores(self, rid: str) -> list[str]:
        """The roaster_ids this address is known under: its own, and any whose site it is."""
        return [rid, *sorted(self.owner.get(rid, set()))]

    def has_opted_out(self, rid: str) -> bool:
        return any(s in self.opted_out for s in self.stores(rid))


def _shared(host: str) -> bool:
    """A host many unrelated domains resolve to (dbt's seed shared_hosts) says nothing about whose store it is."""
    return any(host == h or host.endswith("." + h) for h in SHARED_HOSTS)


def _own_address(host: str) -> bool:
    """One shop's address: its own domain, or its subdomain at a site builder."""
    at_builder = any(host.endswith("." + h) for h in SITE_BUILDERS)
    return at_builder or (registry.is_storefront_host(host) and not _shared(host))


def known(lake: Lake) -> Known:
    """Read from the seed and the lake's registry and probes."""
    out = Known()
    for r in registry.load_seed():
        out.add(r["roaster_id"], set(r["sources"].split("+")), r["opted_out"] == "true")
        out.resolves(r["roaster_id"], r["final_host"])
        out.resolves(r["roaster_id"], r.get("alias_of"))
        if r["platform"] and not r["platform"].startswith(
            "http_"
        ):  # an error, as registry.STATE_SQL reads it
            out.answered.add(r["roaster_id"])

    def read() -> tuple[list, list]:
        con = lake.connect()
        return (
            con.execute(f"select roaster_id, coalesce(source, ''), coalesce(opted_out, false) "
                        f"from {lake.scan('registry')} where roaster_id is not null").fetchall(),
            con.execute(f"select distinct roaster_id, final_host, status = 'ok' from {lake.scan('probes')} "
                        "where roaster_id is not null").fetchall(),
        )  # fmt: skip

    rows, probes = retry_transient(read)
    for rid, source, opted_out in rows:
        out.add(rid, {source}, opted_out)
    for rid, host, ok in probes:
        out.seen_at.setdefault(rid, set()).add(registry.host_key(host or ""))
        if ok:
            out.resolves(rid, host)
            out.answered.add(rid)
    return out


def opted_out_hosts(lake: Lake, k: Known | None = None) -> frozenset[str]:
    """Every address of every shop that opted out, for http.PoliteClient(opted_out=...): the ids and hosts Known has
    as opted out (has_opted_out), and those of each other roaster of such a store (registry.current) or whose site is
    one of them; and every host a probe of those roasters was sent on to, whatever it answered. A host under one of
    these is refused too (registry.within). Worked out from the lake as it is now. Raises when it can't be read: a job must not run as if nobody
    had opted out."""
    k = k or known(lake)
    states = registry.current(lake, doc=False)  # no flags: an opt-out needs none, and none may drop one
    gone = {s.roaster.roaster_id for s in states if s.status == "opted_out"}
    out = {h for h in k.opted_out | set(k.owner) if k.has_opted_out(h)}

    def add(s: registry.RoasterState) -> None:
        out.add(s.roaster.roaster_id)
        hosts = k.seen_at.get(s.roaster.roaster_id, set()) | {registry.host_key(s.roaster.host)}
        out.update(filter(_own_address, hosts))

    for s in states:
        if s.status == "opted_out" or s.canonical_roaster_id in gone:
            add(s)
    for s in states:  # an address already seen to lead to one of those
        if registry.within(s.roaster.host, out):
            add(s)
    return frozenset(out)


KNOWN = "already in the registry"
REDIRECTS_TO_OPTED_OUT = "redirects to a shop that opted out, so it isn't followed and that shop isn't asked"


def skipped(lake: Lake, ids: list[str], opted_out: frozenset[str]) -> tuple[dict[str, str], list[str]]:
    """Of these roasters, the ones not to add, with the reason: opted out, flagged not a roaster by the owner, or in
    the registry already, under this address or another of the same store. One the registry knows only from
    OpenStreetMap isn't skipped: such a roaster is never published (dbt's is_publishable), and adding it gives it a
    source of its own. And, of the ones in the registry under this address, those to ask again: no probe has found
    their shop (it refused, or was down), so the crawl can't read them, and the weekly probe waits two weeks or more
    before it asks. Never one whose address leads to a roaster that opted out or is flagged. Raises RuntimeError if the owner's flags can't be read: adding without them could fetch a site
    the owner ruled out."""
    doc = registry.read_served(lake)
    if doc is False:
        raise RuntimeError("the admin's published flags couldn't be read; try again")
    flagged, not_roasters = registry.source_flags(lake, doc)
    k = known(lake)

    def ruled_out(rid: str) -> str:
        if registry.within(rid, opted_out) or k.has_opted_out(rid):
            return "opted out"
        return "" if not_roasters.isdisjoint(k.stores(rid)) else "marked not a roaster in the admin"

    why = {}
    for rid in ids:
        stores = k.stores(rid)
        if out := ruled_out(rid):
            why[rid] = out
        elif has := [s for s in stores if s in flagged or k.sources.get(s, set()) - {"osm"}]:
            why[rid] = KNOWN + ("" if rid in has else f" as {has[0]}")
    unanswered = (rid for rid, reason in why.items() if reason == KNOWN and rid not in k.answered)
    return why, [rid for rid in unanswered if not any(map(ruled_out, k.seen_at.get(rid, ())))]


def _result(rid: str, why: dict[str, str], again: list[str], probes: dict[str, dict] | None) -> str:
    p = (probes or {}).get(rid)
    answer = f"probe `{p['status']}`, platform `{p['platform'] or 'unknown'}`" if p else ""
    if rid in again:
        if probes is None:
            return f"not added: {why[rid]}; its site would be asked again"
        return f"not added: {why[rid]}; " + (
            f"asked again: {answer}" if p else "its site wasn't asked again yet: send it again"
        )
    if rid in why:
        return f"not added: {why[rid]}"
    if probes is None:
        return "would be added"
    return f"added; {answer or "its site wasn't asked yet, so the weekly probe asks it"}"


def report(
    entries: list[Entry], why: dict[str, str], again: list[str], probes: dict[str, dict] | None
) -> str:
    """What happened to each roaster, as Markdown. again: skipped's. probes: None for a dry run."""
    n = len(entries) - len(why)
    head = f"{'Would add' if probes is None else 'Added'} {n} of {len(entries)} roasters."
    if probes is None:
        head += " Nothing was written, and no site was asked."
    elif n:
        head += " The next weekly run reads their catalogs."
    if again:
        head += f" {len(again)} already in the registry had never answered"
        head += "." if probes is None else f": {sum(r in probes for r in again)} asked again."
    lines = [head, "", "| Roaster | Website | Place | Result |", "|---|---|---|---|"]
    for e in entries:
        place = ", ".join(filter(None, [e.city, e.state]))
        result = _result(e.roaster_id, why, again, probes)
        lines.append(f"| {_cell(e.name)} | `{e.roaster_id}` | {_cell(place)} | {result} |")
    return "\n".join(lines)


def _cell(text: str) -> str:
    return text.replace("|", "/")
