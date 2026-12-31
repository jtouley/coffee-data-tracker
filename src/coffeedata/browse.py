"""Pages for a coffee origin, an origin and process, a process, a roast, a flavor and decaf, and for the roasters of a
state and a city, with a hub for each kind.

They are generated from the served release: the rows site.build reads for catalog.json, with the site's own two
definitions as flags (site.LISTED as `listed`, site.SINGLE_ORIGIN as `single_origin`), so a page and the home page can't
count different coffees. Every figure on a page comes from that page's own rows. A page that no longer has enough
coffees isn't written, listed or linked.

The pages give no median and compare no prices: price_per_100g is each coffee's cheapest bag by weight, often the
largest, which understates a regular bag (#387)."""

from __future__ import annotations

import hashlib
import re
import shutil
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import date
from functools import partial
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit

from jinja2 import Environment

from . import research, site

# An origin, or an origin and process, has a page from this many coffees in stock and roasters selling them.
MIN_COFFEES, MIN_ROASTERS = 20, 10
# A state has a page from this many roasters with coffee in stock, a city from this many with coffee listed: many cities
# have exactly five, and one of them selling out shouldn't take the page away.
MIN_PLACE_ROASTERS = 5
MOST_OF_STATE = 80  # percent of a state's roasters: a city with this many would repeat the state's page
# Roasters write thousands of tasting notes, many nearly the same, so a flavor needs far more coffees than an origin.
MIN_FLAVOR = (100, 30)
# Another spelling of the same flavor.
SPELLINGS = {"smokey": "smoky"}
# Notes without a page: words for quality or feel rather than a flavor ("clean coffee" is a search for something else),
# and the bare word where the page for its other form ("fruity") says the same.
NOT_FLAVORS = {"balanced", "bright", "clean", "creamy", "rich", "smooth", "sweet", "cream", "fruit", "nut"}
MAX_COFFEES, MAX_ROASTERS = 50, 300  # the longest tables a page carries; the catalog has the rest
MAX_MIX = 10  # the most origins, or flavors, a page's mix lists
# The processes with a page: extract.py's, less "other", which is a remainder and not something to look for.
PROCESSES = ("washed", "natural", "honey", "anaerobic")
# What extract.py's _PROCESS and _ROAST group under one word, said on the pages that count it.
GROUPED = {
    "honey": "Honey here also counts pulped natural, semi-washed and wet-hulled coffees.",
    "anaerobic": "Anaerobic here also counts carbonic maceration and co-fermented coffees, washed or natural.",
    "light": "Light here also counts most coffees called light-medium.",
    "dark": "Dark here also counts most coffees called medium-dark, French or Italian roast.",
}
# No page: Indonesia's "honey" is mostly wet-hulled, a different process with no value of its own yet (#252).
NO_PROCESS_PAGE = {("Indonesia", "honey")}
ROASTS = ("light", "medium", "dark")
# Off until is_decaf can be trusted (#401, #402): a store's "decaf" tag marks coffees also sold as regular.
DECAF_PAGES = False
FOLDERS = (
    "origins",
    "processes",
    "roasts",
    "flavors",
    "decaf",
    "roasters",
)  # what write() owns under the site root

# A page's address must not move when the release changes how it spells a country (dbt's origin_names), so it comes
# from the ISO name; these are the ones whose common name is what people look for.
ORIGIN_SLUGS = {
    "Bolivia, Plurinational State of": "bolivia",
    "Congo, The Democratic Republic of the": "dr-congo",
    "Korea, Republic of": "south-korea",
    "Lao People's Democratic Republic": "laos",
    "Taiwan, Province of China": "taiwan",
    "Tanzania, United Republic of": "tanzania",
    "Venezuela, Bolivarian Republic of": "venezuela",
    "Viet Nam": "vietnam",
}


def slugify(name: str) -> str:
    """Lowercase ASCII words joined by hyphens: "Côte d'Ivoire" is cote-d-ivoire."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")


def name_slug(name: str | None) -> str:
    """A flavor's or a city's: an apostrophe joins, so "baker's chocolate" and "bakers chocolate" are one address."""
    slug = slugify(re.sub("['\u2018\u2019]", "", name or ""))
    return SPELLINGS.get(slug, slug)


def origin_slug(iso_name: str) -> str:
    return ORIGIN_SLUGS.get(iso_name) or slugify(iso_name)


def sort_key(name: str | None) -> str:
    """A to Z whatever the case or accents."""
    return unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().casefold()


def catalog_url(**params: str | None) -> str:
    """A link to the catalog pre-filtered to this page's slice."""
    query = urlencode([(k, v) for k, v in params.items() if v])
    return f"catalog/?{query}" if query else "catalog/"


def long_date(day: object) -> str:
    d = date.fromisoformat(str(day)[:10])
    return f"{d:%B} {d.day}, {d:%Y}"


def percent(part: int, whole: int) -> str:
    """A whole percent, half up, that never rounds something to 0% or a part to 100%."""
    if not part or not whole:
        return "0%"
    share = (200 * part + whole) // (2 * whole)
    if share == 0:
        return "under 1%"
    return "over 99%" if share == 100 and part < whole else f"{share}%"


def in_stock(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r["in_stock"]]


def roasters(rows: list[dict]) -> int:
    return len({r["roaster_id"] for r in rows})


def facts(rows: list[dict]) -> dict:
    """The headline numbers of a page, from its own listed coffees."""
    stock = in_stock(rows)
    return {
        "listed": len(rows),
        "in_stock": len(stock),
        "roasters": roasters(stock),
        "roasters_listed": roasters(rows),
        "sold_out": len(rows) - len(stock),
        "sold_out_share": percent(len(rows) - len(stock), len(rows)),
    }


def has_page(rows: list[dict], coffees: int = MIN_COFFEES, sellers: int = MIN_ROASTERS) -> bool:
    stock = in_stock(rows)
    return len(stock) >= coffees and roasters(stock) >= sellers


def pick(rows: list[dict], n: int, release: str) -> list[dict]:
    """n of the coffees, drawn at random for this release: one from each roaster before a second from any, so the
    start of the alphabet, a price or a long catalog can't fill the page. The draw is a hash of the release and the
    coffee, so building a release twice gives the same page. Never by first_seen: a coffee new to the registry may
    only be one the crawler has just learned to read."""
    order = sorted(rows, key=lambda r: hashlib.sha256(f"{release}:{r['coffee_id']}".encode()).digest())
    turn: Counter[str] = Counter()
    turns = []
    for r in order:
        turns.append((turn[r["roaster_id"]], r))
        turn[r["roaster_id"]] += 1
    return [r for _, r in sorted(turns, key=lambda t: t[0])[:n]]


def coffee_table(rows: list[dict], release: str) -> dict:
    """The coffees in stock by roaster A to Z, then by title: all of them, or MAX_COFFEES picked at random."""
    stock = in_stock(rows)
    shown = pick(stock, MAX_COFFEES, release) if len(stock) > MAX_COFFEES else stock
    shown = sorted(shown, key=lambda r: (sort_key(r["roaster_name"]), sort_key(r["title"]), r["coffee_id"]))
    return {"rows": shown, "total": len(stock)}


def store_url(rows: list[dict]) -> str | None:
    """A roaster's store: the site most of its coffees are sold on."""
    hosts: Counter[str] = Counter()
    for r in rows:
        if site.safe_url(r["url"]):
            # A malformed host ("https://[shop.example/x") raises: that link names no store, and never stops the build.
            with suppress(ValueError):
                u = urlsplit(r["url"])
                hosts[f"{u.scheme}://{u.netloc}/"] += 1
    return min(hosts, key=lambda h: (-hosts[h], h)) if hosts else None


def roaster_table(rows: list[dict]) -> dict:
    """The roasters with coffee listed, A to Z. The first MAX_ROASTERS of them."""
    by_roaster = defaultdict(list)
    for r in rows:
        by_roaster[r["roaster_id"]].append(r)
    table = [
        {
            "name": group[0]["roaster_name"] or rid,
            "city": group[0]["roaster_city"],
            "url": store_url(group),
            "in_stock": len(in_stock(group)),
            "id": rid,
        }
        for rid, group in by_roaster.items()
    ]
    table.sort(key=lambda r: (sort_key(r["name"]), r["id"]))
    return {"rows": table[:MAX_ROASTERS], "total": len(table)}


def common(names: Iterable[str]) -> str:
    """The commonest spelling, the first in order on a tie."""
    counts = Counter(names)
    return min(counts, key=lambda n: (-counts[n], n))


class Group(NamedTuple):
    """The coffees of one page, whatever it groups them by."""

    path: str
    name: str
    rows: list[dict]


class Pages:
    """The release's rows, grouped into the pages it supports."""

    def __init__(self, rows: list[dict], release: str = ""):
        self.release = release
        self.listed = [r for r in rows if r["listed"]]
        self.single = [r for r in self.listed if r["single_origin"]]
        by_origin: dict[str, list[dict]] = defaultdict(list)
        for r in self.single:
            by_origin[r["origin_iso"]].append(r)
        self.origins = self._az(
            {
                iso: Group(f"origins/{origin_slug(iso)}/", g[0]["origin_country"], g)
                for iso, g in by_origin.items()
            }
        )
        self.origin_pages = {iso: g for iso, g in self.origins.items() if has_page(g.rows)}
        self.process_pages = {
            (iso, process): Group(f"{origin.path}{process}/", f"{process.capitalize()} {origin.name}", rows)
            for iso, origin in self.origin_pages.items()
            for process in PROCESSES
            if (iso, process) not in NO_PROCESS_PAGE
            and has_page(rows := [r for r in origin.rows if r["process"] == process])
        }
        by_state: dict[str, list[dict]] = defaultdict(list)
        for r in self.listed:
            if r["roaster_state"] in site.STATE_TITLES:  # the values the catalog's State filter offers
                by_state[r["roaster_state"]].append(r)
        self.states = self._az(
            {
                code: Group(f"roasters/{slugify(site.STATE_TITLES[code])}/", site.STATE_TITLES[code], g)
                for code, g in by_state.items()
            }
        )
        self.state_pages = {
            c: g for c, g in self.states.items() if roasters(in_stock(g.rows)) >= MIN_PLACE_ROASTERS
        }
        self.city_pages = self._az(
            {(code, slug): g for code, state in self.state_pages.items() for slug, g in self._cities(state)}
        )
        self.processes = self._stated("processes", "process", PROCESSES, self.single)
        self.roasts = self._stated("roasts", "roast_level", ROASTS, self.listed)
        self.noted = [r for r in self.listed if r["tasting_notes"]]
        self.flavors = self._flavors()
        decaf = [r for r in self.listed if DECAF_PAGES and r["is_decaf"]]
        self.decaf = Group("decaf/", "Decaf", decaf) if has_page(decaf) else None
        self.decaf_origins = {
            iso: Group(f"decaf/{origin_slug(iso)}/", f"Decaf {g.name}", rows)
            for iso, g in self.origins.items()
            if self.decaf and has_page(rows := [r for r in g.rows if r["is_decaf"]])
        }

    @staticmethod
    def _cities(state: Group) -> list[tuple[str, Group]]:
        """The state's cities with enough roasters. None for a city with most of the state's roasters (Washington, DC):
        its page would be nearly the state's again."""
        by_city: dict[str, list[dict]] = defaultdict(list)
        for r in state.rows:
            if slug := name_slug(r["roaster_city"]):
                by_city[slug].append(r)
        return [
            (slug, Group(f"{state.path}{slug}/", f"{common(r['roaster_city'] for r in g)}, {state.name}", g))
            for slug, g in by_city.items()
            if in_stock(g)
            and roasters(g) >= MIN_PLACE_ROASTERS
            and 100 * roasters(g) < MOST_OF_STATE * roasters(state.rows)
        ]

    @staticmethod
    def _stated(folder: str, column: str, values: tuple[str, ...], rows: list[dict]) -> dict[str, Group]:
        """A page for each value roasters state, in the order given."""
        groups = {v: [r for r in rows if r[column] == v] for v in values}
        return {v: Group(f"{folder}/{v}/", v.capitalize(), g) for v, g in groups.items() if has_page(g)}

    def _flavors(self) -> dict[str, Group]:
        """By the note's slug, so "crème brûlée" and "creme brulee" are one page, named by the commoner spelling."""
        by_note: dict[str, dict[str, dict]] = defaultdict(dict)
        spelled: dict[str, list[str]] = defaultdict(list)
        for r in self.noted:
            for note in r["tasting_notes"]:
                if slug := name_slug(note):
                    by_note[slug][r["coffee_id"]] = r
                    spelled[slug].append(note)
        return self._az(
            {
                slug: Group(f"flavors/{slug}/", common(spelled[slug]), list(g.values()))
                for slug, g in by_note.items()
                if slug not in NOT_FLAVORS and has_page(list(g.values()), *MIN_FLAVOR)
            }
        )

    @staticmethod
    def _az(groups: dict) -> dict:
        return dict(sorted(groups.items(), key=lambda kv: sort_key(kv[1].name)))


def neighbours(pages: dict, key: object) -> list[Group]:
    """The pages before and after this one, A to Z."""
    keys = list(pages)
    i = keys.index(key)
    return [pages[k] for k in keys[max(i - 1, 0) : i] + keys[i + 1 : i + 2]]


def mix(rows: list[dict], value, name, link) -> list[dict]:
    """How a page's coffees in stock split by `value` (None is "Not stated"), the largest part first."""
    stock = in_stock(rows)
    counts = Counter(value(r) for r in stock)
    return [
        {
            "name": name(v),
            "n": n,
            "share": percent(n, len(stock)),
            "width": round(100 * n / len(stock), 1),
            "path": link(v),
        }
        for v, n in sorted(counts.items(), key=lambda kv: (kv[0] is None, -kv[1], str(kv[0])))
    ]


def origin_page(pages: Pages, iso: str) -> dict:
    origin = pages.origin_pages[iso]
    f = facts(origin.rows)
    stated = [r for r in in_stock(origin.rows) if r["process"]]
    linked = {process: g.path for (o, process), g in pages.process_pages.items() if o == iso}
    return {
        "template": "origin.html",
        "group": origin,
        "facts": f,
        "h1": f"{origin.name} coffee",
        "title": f"{origin.name} coffee from US roasters",
        "lead": f"{f['in_stock']:,} single-origin {origin.name} coffees in stock from {f['roasters']:,} US roasters",
        "crumbs": [("Origins", "origins/"), (origin.name, origin.path)],
        "about": {"@type": "Country", "name": origin.name},
        "mix": mix(
            origin.rows,
            lambda r: r["process"],
            lambda p: p.capitalize() if p else "Not stated",
            linked.get,
        ),
        "stated": (len(stated), percent(len(stated), f["in_stock"])),
        "table": coffee_table(origin.rows, pages.release),
        "catalog_url": catalog_url(origin=origin.name),
        "origin": origin,
        "process": None,
        "near": neighbours(pages.origin_pages, iso),
        "report": iso in ("Ethiopia", "Kenya"),
        "decaf": pages.decaf_origins[iso].path if iso in pages.decaf_origins else None,
    }


def process_page(pages: Pages, iso: str, process: str) -> dict:
    group, origin = pages.process_pages[iso, process], pages.origin_pages[iso]
    f = facts(group.rows)
    label = group.name
    return {
        "template": "origin.html",
        "group": group,
        "facts": f,
        "h1": f"{label} coffee",
        "title": f"{label} coffee from US roasters",
        "lead": f"{f['in_stock']:,} single-origin {origin.name} coffees counted as {process}, in stock from"
        f" {f['roasters']:,} US roasters",
        "partial": GROUPED.get(process),
        "crumbs": [("Origins", "origins/"), (origin.name, origin.path), (process.capitalize(), group.path)],
        "about": {"@type": "Country", "name": origin.name},
        "table": coffee_table(group.rows, pages.release),
        "catalog_url": catalog_url(origin=origin.name, process=process),
        "origin": origin,
        "process": process,
        "siblings": [g for (o, p), g in pages.process_pages.items() if o == iso and p != process],
        "elsewhere": [g for (o, p), g in pages.process_pages.items() if o != iso and p == process],
    }


def origin_mix(pages: Pages, rows: list[dict]) -> dict:
    """Where a page's coffees come from: its single origins in stock, by country."""
    single = [r for r in rows if r["single_origin"]]
    origins = mix(
        single,
        lambda r: r["origin_iso"],
        lambda iso: pages.origins[iso].name,
        lambda iso: pages.origin_pages[iso].path if iso in pages.origin_pages else None,
    )
    stated = len(in_stock(single))
    return {
        "rows": origins[:MAX_MIX],
        "of": len(origins),
        "stated": (stated, percent(stated, len(in_stock(rows)))),
    }


def flavor_mix(pages: Pages, rows: list[dict], leave_out: str = "") -> dict:
    """The flavors with a page that a page's coffees in stock name most, as a share of the coffees with any notes. One
    coffee can name several."""
    stock = in_stock(rows)
    noted = [r for r in stock if r["tasting_notes"]]
    counts = Counter(slug for r in noted for slug in {name_slug(n) for n in r["tasting_notes"]})
    named = [(slug, n) for slug, n in counts.items() if slug in pages.flavors and slug != leave_out]
    named.sort(key=lambda kv: (-kv[1], kv[0]))
    shown = [
        {
            "name": pages.flavors[slug].name.capitalize(),
            "n": n,
            "share": percent(n, len(noted)),
            "width": round(100 * n / len(noted), 1),
            "path": pages.flavors[slug].path,
        }
        for slug, n in named[:MAX_MIX]
    ]
    return {"rows": shown, "stated": (len(noted), percent(len(noted), len(stock)))}


def related_flavors(pages: Pages, slug: str) -> list[Group]:
    """The flavors named with the same last word ("dark chocolate" for "chocolate"), then the ones beside it A to Z."""
    word = slug.split("-")[-1]
    same = [g for s, g in pages.flavors.items() if s != slug and s.split("-")[-1] == word]
    return same + [g for g in neighbours(pages.flavors, slug) if g not in same]


def coffees_page(pages: Pages, group: Group, **page) -> dict:
    """What the process, roast, flavor and decaf pages share: counts, origins, flavors and the coffees."""
    f = facts(group.rows)
    return {
        "template": "coffees.html",
        "group": group,
        "facts": f,
        "lead": f"{f['in_stock']:,} {page.pop('what')} in stock from {f['roasters']:,} US roasters",
        "origins": origin_mix(pages, group.rows),
        "flavors": flavor_mix(pages, group.rows, page.pop("flavor", "")),
        "table": coffee_table(group.rows, pages.release),
        "catalog_url": catalog_url(),
        "single": False,
    } | page


def by_process_page(pages: Pages, process: str) -> dict:
    group = pages.processes[process]
    return coffees_page(
        pages,
        group,
        h1=f"{group.name} coffee",
        title=f"{group.name} process coffee from US roasters",
        what=f"single-origin coffees counted as {process},",
        partial=GROUPED.get(process),
        catalog_url=catalog_url(process=process),
        crumbs=[("Processes", "processes/"), (group.name, group.path)],
        near=[g for p, g in pages.processes.items() if p != process],
        single=True,  # as the home page's process chart counts them
    )


def roast_page(pages: Pages, roast: str) -> dict:
    group = pages.roasts[roast]
    return coffees_page(
        pages,
        group,
        h1=f"{group.name} roast coffee",
        title=f"{group.name} roast coffee from US roasters",
        what=f"coffees counted as {roast} roast,",
        partial=f"{GROUPED.get(roast, '')} Roasters choose their own words, so one’s medium can be another’s dark.".strip(),
        crumbs=[("Roasts", "roasts/"), (group.name, group.path)],
        near=[g for r, g in pages.roasts.items() if r != roast],
    )


def flavor_page(pages: Pages, slug: str) -> dict:
    group = pages.flavors[slug]
    return coffees_page(
        pages,
        group,
        h1=f"Coffee with {group.name} notes",
        title=f"{group.name.capitalize()} coffee: tasting notes at US roasters",
        what=f"coffees with {group.name} among their tasting notes,",
        partial=f"These coffees have “{group.name}” as a tasting note of its own, not only as part of a longer one."
        " Some may be flavored coffees, so check the roaster’s page.",
        describe="The roasters’ own words. Some may be flavored.",
        catalog_url=catalog_url(q=group.name),
        flavor=slug,
        crumbs=[("Flavors", "flavors/"), (group.name.capitalize(), group.path)],
        near=related_flavors(pages, slug),
    )


def decaf_page(pages: Pages, iso: str | None = None) -> dict:
    group = pages.decaf_origins[iso] if iso else pages.decaf
    assert group is not None  # plan() lists it only when there is one
    crumbs = [("Decaf", "decaf/")]
    return coffees_page(
        pages,
        group,
        h1=f"{group.name} coffee",
        title=f"{group.name} coffee from US roasters",
        what=f"single-origin decaf coffees from {pages.origins[iso].name}," if iso else "decaf coffees",
        partial="We don’t record how a coffee was decaffeinated yet. The roaster’s page often says.",
        crumbs=[*crumbs, (pages.origins[iso].name, group.path)] if iso else crumbs,
        near=[g for i, g in pages.decaf_origins.items() if i != iso],
        describe="How they taste, and where to buy them."
        if iso
        else "Where they come from and how they taste.",
        single=bool(iso),
    )


def place_page(pages: Pages, place: Group, **page) -> dict:
    """What a state's and a city's page share: the counts, the roasters and where their coffee comes from."""
    f = facts(place.rows)
    return {
        "template": "roasters.html",
        "group": place,
        "facts": f,
        "lead": f"{f['in_stock']:,} coffees in stock from {f['roasters']:,} {place.name} roasters",
        "partial": f"These are the roasters whose online stores we can read so far, not every roaster in {place.name}.",
        "origins": origin_mix(pages, place.rows),
        "table": roaster_table(place.rows),
    } | page


def city_page(pages: Pages, code: str, slug: str) -> dict:
    city, state = pages.city_pages[code, slug], pages.state_pages[code]
    name = city.name.removesuffix(f", {state.name}")
    # The catalog's search reads a state's name as the state, and that name with "City" after it as the city.
    search = f"{name} City" if name in site.STATE_TITLES.values() else name
    return place_page(
        pages,
        city,
        h1=f"{city.name} coffee roasters",
        title=f"Coffee roasters in {city.name}",
        crumbs=[("Roasters", "roasters/"), (state.name, state.path), (name, city.path)],
        about={"@type": "City", "name": name, "containedInPlace": {"@type": "State", "name": state.name}},
        state=state,
        search=search,
        catalog_url=catalog_url(state=code, q=search),
        near=[state, *(g for (c, s), g in pages.city_pages.items() if c == code and s != slug)],
    )


def state_page(pages: Pages, code: str) -> dict:
    state = pages.state_pages[code]
    return place_page(
        pages,
        state,
        h1=f"{state.name} coffee roasters",
        title=f"Coffee roasters in {state.name}",
        crumbs=[("Roasters", "roasters/"), (state.name, state.path)],
        about={"@type": "State", "name": state.name},
        state=state,
        catalog_url=catalog_url(state=code),
        cities=[g for (c, _), g in pages.city_pages.items() if c == code],
        near=neighbours(pages.state_pages, code),
    )


def hub_rows(groups: dict[str, Group]) -> list[dict]:
    """A hub's table, A to Z: each page with its own counts."""
    return [{"group": g, "facts": facts(g.rows)} for g in groups.values()]


def origins_hub(pages: Pages) -> dict:
    children: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for (iso, process), g in pages.process_pages.items():
        children[pages.origin_pages[iso].path].append((process, g.path))
    f = facts(pages.single)
    return {
        "template": "hub.html",
        "column": "Origin",
        "az": True,
        "h1": "Coffee by origin",
        "title": "Coffee by origin, from US roasters",
        "lead": f"{f['in_stock']:,} single-origin coffees in stock from {f['roasters']:,} US roasters, in"
        f" {sum(bool(in_stock(g.rows)) for g in pages.origins.values()):,} origin countries",
        "crumbs": [("Origins", "origins/")],
        "table": hub_rows(pages.origin_pages),
        "children": children,
        "total": {"name": "All single origins", "facts": f},
        "rest": [g.name for iso, g in pages.origins.items() if iso not in pages.origin_pages],
    }


def roasters_hub(pages: Pages) -> dict:
    f = facts(pages.listed)
    return {
        "template": "hub.html",
        "column": "State",
        "az": True,
        "h1": "Coffee roasters by state",
        "title": "US coffee roasters by state",
        "lead": f"{f['in_stock']:,} coffees in stock from {f['roasters']:,} US roasters",
        "partial": "These are the roasters whose online stores we can read so far, not every roaster in a state, so"
        " the counts don’t show which state has the most.",
        "crumbs": [("Roasters", "roasters/")],
        "table": hub_rows(pages.state_pages),
        "children": {},
        "total": {"name": "All roasters with coffee in stock", "facts": f},
        "rest": [g.name for code, g in pages.states.items() if code not in pages.state_pages],
    }


def simple_hub(rows: list[dict], groups: dict[str, Group], column: str, total: str, **page) -> dict:
    """The hub of the processes, the roasts or the flavors: `rows` are the coffees that state one at all."""
    f = facts(rows)
    return {
        "template": "hub.html",
        "column": column,
        "lead": f"{f['in_stock']:,} {page.pop('what')} in stock from {f['roasters']:,} US roasters",
        "table": hub_rows(groups),
        "children": {},
        "total": {"name": total, "facts": f},
        "rest": [],
    } | page


def processes_hub(pages: Pages) -> dict:
    return simple_hub(
        [r for r in pages.single if r["process"]],
        pages.processes,
        "Process",
        "All single origins with a process",
        what="single-origin coffees that state a process,",
        h1="Coffee by process",
        title=f"Coffee by process: {', '.join(pages.processes)}",
        partial="The process is how picked coffee fruit becomes dried seeds, ready to roast. The last row also counts processes"
        " without a page here.",
        crumbs=[("Processes", "processes/")],
    )


def roasts_hub(pages: Pages) -> dict:
    return simple_hub(
        [r for r in pages.listed if r["roast_level"]],
        pages.roasts,
        "Roast",
        "All coffees with a roast",
        what="coffees that state a roast,",
        h1="Coffee by roast",
        title=f"Coffee by roast: {', '.join(pages.roasts)}",
        partial="Roasters choose these words themselves, so one roaster’s medium can be another’s dark.",
        crumbs=[("Roasts", "roasts/")],
    )


def flavors_hub(pages: Pages) -> dict:
    return simple_hub(
        pages.noted,
        pages.flavors,
        "Flavor",
        "All coffees with tasting notes",
        what="coffees with tasting notes,",
        h1="Coffee by flavor",
        title="Coffee by tasting note, from US roasters",
        partial="A coffee with several notes counts under each, so the rows can add up to more than the total.",
        az=True,
        crumbs=[("Flavors", "flavors/")],
    )


def jsonld(page: dict, url: str, day: str, home: str) -> dict:
    """The page as a schema.org CollectionPage with its breadcrumbs. A hub lists its pages. The coffees aren't marked
    up as products: this site doesn't sell them."""
    crumbs = [("registry.coffee", ""), *page["crumbs"]]
    doc = {
        "@type": "CollectionPage",
        "@id": url,
        "url": url,
        "name": page["h1"],
        "description": page["description"],
        "dateModified": day,
        "inLanguage": "en",
        "isPartOf": {"@type": "WebSite", "name": "registry.coffee", "url": f"{home}/"},
        "isBasedOn": f"{home}/catalog/catalog.json",
        "breadcrumb": {
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": i, "name": name, "item": f"{home}/{path}"}
                for i, (name, path) in enumerate(crumbs, 1)
            ],
        },
    }
    if "about" in page:
        doc["about"] = page["about"]
    if page["template"] == "hub.html":
        doc["mainEntity"] = {
            "@type": "ItemList",
            "numberOfItems": len(page["table"]),
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": i,
                    "name": r["group"].name,
                    "url": f"{home}/{r['group'].path}",
                }
                for i, r in enumerate(page["table"], 1)
            ],
        }
    return {"@context": "https://schema.org/"} | doc


def plan(pages: Pages) -> dict[str, Callable[[], dict]]:
    """Each page to write, by its address, hubs first; a hub only when it has a page to list. Two pages at one address
    would silently overwrite each other, so that fails the build."""
    todo: list[tuple[str, Callable[[], dict]]] = []
    if pages.origin_pages:
        todo.append(("origins/", partial(origins_hub, pages)))
    if pages.state_pages:
        todo.append(("roasters/", partial(roasters_hub, pages)))
    for groups, folder, hub, make in (
        (pages.processes, "processes/", processes_hub, by_process_page),
        (pages.roasts, "roasts/", roasts_hub, roast_page),
        (pages.flavors, "flavors/", flavors_hub, flavor_page),
    ):
        if groups:
            todo.append((folder, partial(hub, pages)))
            todo += [(g.path, partial(make, pages, key)) for key, g in groups.items()]
    if pages.decaf:
        todo.append((pages.decaf.path, partial(decaf_page, pages)))
        todo += [(g.path, partial(decaf_page, pages, iso)) for iso, g in pages.decaf_origins.items()]
    todo += [(g.path, partial(origin_page, pages, iso)) for iso, g in pages.origin_pages.items()]
    todo += [(g.path, partial(process_page, pages, *key)) for key, g in pages.process_pages.items()]
    todo += [(g.path, partial(state_page, pages, code)) for code, g in pages.state_pages.items()]
    todo += [(g.path, partial(city_page, pages, *key)) for key, g in pages.city_pages.items()]
    if twice := [path for path, n in Counter(path for path, _ in todo).items() if n > 1]:
        raise ValueError(f"two pages share an address: {twice}")
    return dict(todo)


# The rest of each page's meta description, after its counts and date, where the page has none of its own ("describe").
DESCRIPTIONS = {
    "origin.html": "Each links to its roaster’s own page.",
    "coffees.html": "Where they come from and how they taste.",
    "roasters.html": "Only the roasters whose stores we can read so far.",
    "hub.html": "Read once a week from roasters’ own online stores.",
}


def write(
    out: Path,
    release: dict,
    rows: list[dict],
    link: dict,
    env: Environment,
    collector: str | None = None,
) -> dict[str, str]:
    """Write every page the release supports, the price reports included, and remove the ones it no longer does.
    Returns each page's path and date, for the sitemap and the links to them."""
    for folder in FOLDERS:
        shutil.rmtree(out / folder, ignore_errors=True)
    day = release.get("release_run_date") or ""
    pages = Pages(rows if day and release.get("release_build_id") else [], day)
    todo = plan(pages)
    reports = research.write(out, release, rows, link, env, linked=todo, collector=collector)
    all_pages = reports | dict.fromkeys(todo, day)
    home = str(link["site"])
    coverage = {
        "in_stock": len(in_stock(pages.listed)),
        "single": len(in_stock(pages.single)),
        "share_of_single": lambda n: percent(n, len(in_stock(pages.single))),
        "share_of_all": lambda n: percent(n, len(in_stock(pages.listed))),
        "roasters": roasters(pages.listed),
        "single_sold_out": facts(pages.single)["sold_out_share"],
        "sold_out": facts(pages.listed)["sold_out_share"],
    }
    page_usage = site.usage("browse", release, collector)
    for path, build_page in todo.items():
        page = build_page()
        page["description"] = (
            f"{page['lead']}, as of {long_date(day)}. {page.get('describe') or DESCRIPTIONS[page['template']]}"
        )
        url = f"{home}/{path}"
        section = (
            "origins" if path.startswith("origins/") else "roasters" if path.startswith("roasters/") else ""
        )
        html = env.get_template(page["template"]).render(
            **page,
            url=url,
            root="../" * path.count("/"),
            links=link,
            day=day,
            release_date=long_date(day),
            coverage=coverage,
            reports=reports,
            written=todo,
            pages=all_pages,
            nav=section,
            nav_exact=path in ("origins/", "roasters/"),
            usage=page_usage,
            jsonld=site.jsonld_script(jsonld(page, url, day, home)),
        )
        (out / path).mkdir(parents=True, exist_ok=True)
        (out / path / "index.html").write_text(site.with_csp(html, collector))
    return all_pages
