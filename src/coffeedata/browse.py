"""Pages for a coffee origin, an origin and process, and a state's roasters, with the /origins/ and /roasters/ hubs.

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
from collections.abc import Callable
from contextlib import suppress
from datetime import date
from functools import partial
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from jinja2 import Environment

from . import research, site

# An origin, or an origin and process, has a page from this many coffees in stock and roasters selling them.
MIN_COFFEES, MIN_ROASTERS = 20, 10
MIN_STATE_ROASTERS = 5  # a state has a page from this many roasters with coffee in stock
MAX_COFFEES, MAX_ROASTERS = 50, 300  # the longest tables a page carries; the catalog has the rest
MAX_ORIGINS = 10  # origins in a state's mix
# The processes with a page: extract.py's, less "other", which is a remainder and not something to look for.
PROCESSES = ("washed", "natural", "honey", "anaerobic")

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


def origin_slug(iso_name: str) -> str:
    return ORIGIN_SLUGS.get(iso_name) or slugify(iso_name)


def sort_key(name: str | None) -> str:
    """A to Z whatever the case or accents."""
    return unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().casefold()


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


def has_page(rows: list[dict]) -> bool:
    stock = in_stock(rows)
    return len(stock) >= MIN_COFFEES and roasters(stock) >= MIN_ROASTERS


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


class Group(NamedTuple):
    """The coffees of one page: an origin, an origin and process, or a state."""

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
            if has_page(rows := [r for r in origin.rows if r["process"] == process])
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
            c: g for c, g in self.states.items() if roasters(in_stock(g.rows)) >= MIN_STATE_ROASTERS
        }

    @staticmethod
    def _az(groups: dict[str, Group]) -> dict[str, Group]:
        return dict(sorted(groups.items(), key=lambda kv: sort_key(kv[1].name)))


def neighbours(pages: dict[str, Group], key: str) -> list[Group]:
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
        "origin": origin,
        "process": None,
        "near": neighbours(pages.origin_pages, iso),
        "report": iso in ("Ethiopia", "Kenya"),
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
        "lead": f"{f['in_stock']:,} single-origin {origin.name} coffees listed as {process}, in stock from"
        f" {f['roasters']:,} US roasters",
        "crumbs": [("Origins", "origins/"), (origin.name, origin.path), (process.capitalize(), group.path)],
        "about": {"@type": "Country", "name": origin.name},
        "table": coffee_table(group.rows, pages.release),
        "origin": origin,
        "process": process,
        "siblings": [g for (o, p), g in pages.process_pages.items() if o == iso and p != process],
        "elsewhere": [g for (o, p), g in pages.process_pages.items() if o != iso and p == process],
    }


def state_page(pages: Pages, code: str) -> dict:
    state = pages.state_pages[code]
    f = facts(state.rows)
    single = [r for r in state.rows if r["single_origin"]]
    origins = mix(
        single,
        lambda r: r["origin_iso"],
        lambda iso: pages.origins[iso].name,
        lambda iso: pages.origin_pages[iso].path if iso in pages.origin_pages else None,
    )
    return {
        "template": "roasters.html",
        "group": state,
        "facts": f,
        "h1": f"{state.name} coffee roasters",
        "title": f"Coffee roasters in {state.name}",
        "lead": f"{f['in_stock']:,} coffees in stock from {f['roasters']:,} {state.name} roasters",
        "partial": f"These are the roasters whose online stores we can read so far, not every roaster in {state.name}.",
        "crumbs": [("Roasters", "roasters/"), (state.name, state.path)],
        "about": {"@type": "State", "name": state.name},
        "mix": origins[:MAX_ORIGINS],
        "origins": len(origins),
        "stated": (len(in_stock(single)), percent(len(in_stock(single)), f["in_stock"])),
        "table": roaster_table(state.rows),
        "near": neighbours(pages.state_pages, code),
    }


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
        "kind": "origins",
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
        "kind": "states",
        "h1": "Coffee roasters by state",
        "title": "US coffee roasters by state",
        "lead": f"{f['in_stock']:,} coffees in stock from {f['roasters']:,} US roasters",
        "partial": "These are the roasters whose online stores we can read so far, not every roaster in a state, so"
        " the counts don’t show which state has the most.",
        "crumbs": [("Roasters", "roasters/")],
        "table": hub_rows(pages.state_pages),
        "children": {},
        "total": {"name": "All roasters in the registry", "facts": f},
        "rest": [g.name for code, g in pages.states.items() if code not in pages.state_pages],
    }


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
    todo += [(g.path, partial(origin_page, pages, iso)) for iso, g in pages.origin_pages.items()]
    todo += [(g.path, partial(process_page, pages, *key)) for key, g in pages.process_pages.items()]
    todo += [(g.path, partial(state_page, pages, code)) for code, g in pages.state_pages.items()]
    if twice := [path for path, n in Counter(path for path, _ in todo).items() if n > 1]:
        raise ValueError(f"two pages share an address: {twice}")
    return dict(todo)


# The rest of each page's meta description, after its counts and date.
DESCRIPTIONS = {
    "origin.html": "Each coffee links to its roaster, with sold-out counts and what the data leaves out.",
    "roasters.html": "Every roaster with coffee listed, A to Z, with its city and a link to its store.",
    "hub.html": "Read once a week from roasters’ own online stores.",
}


def write(out: Path, release: dict, rows: list[dict], link: dict, env: Environment) -> dict[str, str]:
    """Write every page the release supports, the price reports included, and remove the ones it no longer does.
    Returns each page's path and date, for the sitemap and the links to them."""
    for folder in ("origins", "roasters"):
        shutil.rmtree(out / folder, ignore_errors=True)
    day = release.get("release_run_date") or ""
    pages = Pages(rows if day and release.get("release_build_id") else [], day)
    todo = plan(pages)
    reports = research.write(out, release, rows, link, env, linked=todo)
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
    for path, build_page in todo.items():
        page = build_page()
        page["description"] = f"{page['lead']}, as of {long_date(day)}. {DESCRIPTIONS[page['template']]}"
        url = f"{home}/{path}"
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
            jsonld=site.jsonld_script(jsonld(page, url, day, home)),
        )
        (out / path).mkdir(parents=True, exist_ok=True)
        (out / path / "index.html").write_text(site.with_csp(html))
    return reports | dict.fromkeys(todo, day)
