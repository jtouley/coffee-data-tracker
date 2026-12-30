"""Spike: what a place's own website says about roasting and selling bags. It records facts and decides nothing.

    python eval/roast_check/site_check.py IN.jsonl OUT.jsonl [TEXT.jsonl]

IN has one place per line (id, name, city, state, domain). A place already in OUT is skipped; each result is appended
as it comes. At most four pages per place: the home page, then one same-site link from it for each of roasting, about
and shop. No URL is guessed (only www.<domain>, when the bare host can't be reached). OUT holds no full page text.
TEXT, when named, gets each page's visible text for the labelers of a test set, who don't open the sites.

Every request is the screen's client's (robots.txt, pacing, user agent, address and redirect guards), with one try.
A challenge, 401, 403, 429 or 5xx ends the place. A home page with almost no visible text is rendered in Chromium, if
Playwright is installed, and Chromium has no network of its own: see Gate and render.
"""

from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx

from coffeedata import registry, screen, screen_rules
from coffeedata.http import (
    USER_AGENT,
    Blocked,
    DeadlineReached,
    PoliteClient,
    RobotsUnavailable,
    is_challenge,
    unavailable_reason,
)
from coffeedata.netguard import OffSiteRedirect, RefusedAddress, on_site

MAX_REQUESTS = 12  # per place without a browser: four pages, their robots.txt and redirects
MAX_BROWSER_REQUESTS = 60  # per place, once a browser is needed
MAX_PAGE_LOADS = 25  # requests one rendered page may make
RENDER_S = 30.0
MAX_BYTES = 5 * 2**20
MAX_HTML = 2_000_000  # characters parsed
THIN_TEXT = 200  # fewer visible characters than this: built by JavaScript, or empty
AROUND = 40  # characters kept on each side of a roasting phrase
MAX_PHRASES = 10
MAX_TEXT = 20_000  # characters of a page's text kept for labelers

KINDS = (
    ("roasting", re.compile(r"\broast(?:ing|ery)\b")),
    ("about", re.compile(r"\b(?:about|story)\b")),
    ("shop", re.compile(r"\b(?:shop|coffees?|beans?|store)\b")),
)
NOT_A_PAGE = re.compile(r"\.(?:pdf|jpe?g|png|gif|webp|svg|zip|mp4|ics)$|/(?:cart|account|login)\b", re.I)
CLOSED = re.compile(
    r"\b(?:permanently closed|closed (?:our|its) doors|closed (?:permanently|for good)|"
    r"closing (?:our doors|for good|permanently)|ceased (?:operations|trading)|(?:gone )?out of business|"
    r"no longer in business)\b",
    re.I,
)
PARKED = re.compile(
    r"\b(?:this domain (?:name )?(?:is|may be) (?:for sale|parked)|buy this domain|this domain has expired|"
    r"the domain [\w.-]+ is for sale)\b",
    re.I,
)
PARKING_HOSTS = ("sedoparking.com", "sedo.com", "hugedomains.com", "dan.com", "afternic.com", "bodis.com")
ADD_TO_CART = re.compile(r"\badd to (?:cart|bag|basket)\b", re.I)
BAG_WORDS = re.compile(
    r"\b(?:\d+(?:\.\d+)?\s?(?:oz|ounces?|lbs?|g|grams?|kg)|whole[- ]beans?|ground)\b", re.I
)
TRACKERS = (
    "google-analytics.com", "googletagmanager.com", "doubleclick.net", "facebook.net", "facebook.com",
    "hotjar.com", "segment.com", "segment.io", "klaviyo.com", "clarity.ms", "tiktok.com", "nr-data.net",
)  # fmt: skip
RENDER_TYPES = ("document", "script", "xhr", "fetch")
# Chromium with no network: its proxy is a closed port (loopback included), it resolves no name, and no UDP
OFFLINE = {
    "proxy": {"server": "http://127.0.0.1:9", "bypass": "<-loopback>"},
    "args": [
        "--host-resolver-rules=MAP * ~NOTFOUND",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    ],
}


class Stop(Exception):
    """The place ends here."""

    def __init__(self, outcome: str, why: str) -> None:
        super().__init__(why)
        self.outcome, self.why = outcome, why


class Skip(Exception):
    """This page isn't read; the place goes on."""


class NoBrowser(Exception):
    pass


def refusal(status: int | None) -> bool:
    return status is not None and (status in (401, 403, 429, 430) or status >= 500)


# --- one page ----------------------------------------------------------------------------------------------------


class _Page(HTMLParser):
    """A page's visible text and its links with their anchor text. Data only: nothing in it is run or followed."""

    HIDDEN = ("script", "style", "noscript", "template", "svg", "title")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.links: list[tuple[str, list[str]]] = []
        self._hidden = 0
        self._link: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.HIDDEN:
            self._hidden += 1
        elif tag == "a" and a.get("href"):
            self._link = []
            self.links.append((a["href"], self._link))
        elif tag == "input" and (a.get("type") or "").lower() in ("submit", "button"):
            self.text.append(a.get("value") or "")

    def handle_endtag(self, tag):
        if tag in self.HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag == "a":
            self._link = None

    def handle_data(self, data):
        if not self._hidden:
            self.text.append(data)
            if self._link is not None:
                self._link.append(data)


def parse(html: str) -> tuple[str, list[tuple[str, str]]]:
    p = _Page()
    p.feed(html[:MAX_HTML])
    p.close()
    text = " ".join(" ".join(p.text).replace("\u2019", "'").split())
    return text, [(href, " ".join(" ".join(words).split())) for href, words in p.links]


def choose_links(base: str, links: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Up to three (url, kind): the first same-site link of each kind, in KINDS' order."""
    host = urlsplit(base).hostname or ""
    pages = []
    for href, anchor in links:
        try:
            url = urldefrag(urljoin(base, href.strip())).url
            u = urlsplit(url)
            same = u.scheme in ("http", "https") and on_site(u.hostname, host)
        except ValueError:
            continue
        if same and u.path not in ("", "/") and not NOT_A_PAGE.search(u.path):
            pages.append((url, re.sub(r"[^a-z0-9]+", " ", f"{u.path} {anchor}".lower())))
    out: list[tuple[str, str]] = []
    for kind, words in KINDS:
        taken = {u for u, _ in out}
        if found := next((u for u, said in pages if u not in taken and words.search(said)), None):
            out.append((found, kind))
    return out


def fetch(c: PoliteClient, url: str) -> httpx.Response:
    """One GET through the client. Stop: the place ends. Skip: only this page is left out."""
    try:
        r = c.get(url)
    except Blocked as e:
        if e.robots_status in (401, 403):
            raise Stop("refused", f"robots_{e.robots_status}") from e
        raise Skip("robots") from e
    except RobotsUnavailable as e:
        if e.challenge or refusal(e.http_status) or e.kind == "refused_address":
            raise Stop("refused", e.kind or "robots_unavailable") from e
        raise Stop("unreachable", e.kind or "robots_unavailable") from e
    except httpx.HTTPStatusError as e:
        raise Stop("refused", f"http_{e.response.status_code}") from e
    except (RefusedAddress, OffSiteRedirect) as e:
        raise Stop("refused", "refused_address") from e
    except httpx.HTTPError as e:
        raise Skip(type(e).__name__) from e
    if is_challenge(r):
        raise Stop("refused", "challenge")
    if refusal(r.status_code):
        raise Stop("refused", f"http_{r.status_code}")
    return r


# --- the browser -------------------------------------------------------------------------------------------------


@dataclass
class Gate:
    """Every request a rendered page makes. None reaches the network from the browser: a GET we allow is made by
    our own client (robots.txt, pacing, user agent, address and redirect guards) and handed back; the rest abort."""

    client: PoliteClient
    url: str  # the page being rendered
    html: str  # its plain HTML, already fetched: not asked for again
    ends: float = field(default_factory=lambda: time.monotonic() + RENDER_S)
    loads: int = 0
    stop: Stop | None = None

    def allowed(self, request) -> bool:
        u = urlsplit(request.url)
        host = u.hostname or ""
        if self.stop or time.monotonic() >= self.ends or self.loads >= MAX_PAGE_LOADS:
            return False
        if request.method != "GET" or u.scheme not in ("http", "https"):
            return False
        if request.resource_type not in RENDER_TYPES or any(on_site(host, t) for t in TRACKERS):
            return False
        # a frame or a script-driven navigation stays on the site
        return request.resource_type != "document" or on_site(host, urlsplit(self.url).hostname or "")

    def handle(self, route) -> None:
        request = route.request
        if request.url == self.url and request.resource_type == "document" and request.method == "GET":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.html)
            return
        if not self.allowed(request):
            route.abort()
            return
        self.loads += 1
        try:
            r = fetch(self.client, request.url)
        except Stop as e:
            # a refusal ends the place; an address we never connect to, or a host that is down, only loses this request
            if e.outcome == "refused" and e.why != "refused_address":
                self.stop = e
            route.abort()
        except (Skip, DeadlineReached):
            route.abort()
        except Exception:  # noqa: BLE001 - a handler that raises would leave the request hanging
            route.abort()
        else:
            keep = ("content-type", "access-control-allow-origin")
            headers = {k: r.headers[k] for k in keep if k in r.headers}
            route.fulfill(status=r.status_code, headers=headers, body=r.content)


def render(c: PoliteClient, url: str, html: str) -> str:
    """The page after its JavaScript ran, in a Chromium with no network of its own (OFFLINE), so anything Gate
    doesn't answer fails."""
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as e:
        raise NoBrowser from e
    gate = Gate(c, url, html)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**OFFLINE)
            try:
                context = browser.new_context(
                    user_agent=USER_AGENT, service_workers="block", accept_downloads=False
                )
                context.route("**/*", gate.handle)
                # a routed socket that is never connected to its server is a mock: nothing to do with it
                context.route_web_socket("**/*", lambda ws: None)
                page = context.new_page()
                page.goto(url, timeout=RENDER_S * 1000, wait_until="load")
                page.wait_for_timeout(1000)  # what the page asks for after load
                # a locator's read has a timeout (page.content has none: a script that never yields would hang it)
                rendered = page.locator("html").inner_html(timeout=5000)
            finally:
                browser.close()
    except Error as e:  # no browser installed, or the page didn't load in time
        if gate.stop is None:
            raise NoBrowser from e
    if gate.stop:
        raise gate.stop
    return rendered


# --- one place ---------------------------------------------------------------------------------------------------


def _phrases(rec: dict, text: str, url: str) -> None:
    for m in screen_rules.ROAST_WORDS.finditer(text):
        if len(rec["roast_phrases"]) >= MAX_PHRASES:
            return
        around = text[max(0, m.start() - AROUND) : m.end() + AROUND]
        found = {"phrase": m.group(0), "context": around, "page": url}
        if all(f["context"] != around for f in rec["roast_phrases"]):
            rec["roast_phrases"].append(found)


def note(rec: dict, html: str, text: str, url: str, name: str, known: screen_rules.KnownRoasters) -> None:
    """What one page's text says, added to the record."""
    rec["texts"].append({"url": url, "text": text[:MAX_TEXT]})
    _phrases(rec, text, url)
    if not rec["serves_other"] and (said := screen_rules.home_signals(text, name, known)["serves_phrase"]):
        rec["serves_other"] = {"phrase": said, "page": url}
    if not rec["closed_phrase"] and (m := CLOSED.search(text)):
        rec["closed_phrase"] = {"phrase": m.group(0), "page": url}
    if not rec["sells_bags"]:
        # both of the screen's catalog platforms (screen.PAGE_SIZES), read from the markup alone
        if (marker := screen._marker(html)) in screen.PAGE_SIZES:
            rec["sells_bags"] = {"by": f"catalog:{marker}", "page": url}
        elif ADD_TO_CART.search(text) and (m := BAG_WORDS.search(text)):
            rec["sells_bags"] = {"by": f"add_to_cart:{m.group(0).lower()}", "page": url}


def _home(c: PoliteClient, domain: str) -> httpx.Response:
    """The home page. www. only when the bare host can't be reached at all, never after an answer."""
    hosts = (domain, f"www.{domain}")
    for host in hosts:
        try:
            return fetch(c, f"https://{host}/")
        except Stop as e:
            down = isinstance(e.__cause__, RobotsUnavailable) and e.__cause__.unreachable
            if not down or host == hosts[-1]:
                raise
        except Skip as e:
            if not isinstance(e.__cause__, httpx.ConnectError) or host == hosts[-1]:
                raise
    raise AssertionError("unreachable")


def _html_of(c: PoliteClient, rec: dict, r: httpx.Response, may_render: bool) -> tuple[str, str, list]:
    """(html, visible text, links) of a fetched page, rendered first when it is built by JavaScript."""
    html = r.text
    text, links = parse(html)
    if len(text) >= THIN_TEXT or not may_render or "<script" not in html.lower() or PARKED.search(text):
        return html, text, links
    c.max_requests = MAX_BROWSER_REQUESTS
    try:
        rendered = render(c, str(r.url), html)
    except NoBrowser:
        rec["needs_browser"] = True
        return html, text, links
    rec["used_browser"] = True
    return (html + rendered, *parse(rendered))


def _visit(c: PoliteClient, domain: str, name: str, known, rec: dict) -> None:
    try:
        r = _home(c, domain)
    except Skip as e:
        raise Stop("robots" if str(e) == "robots" else "unreachable", str(e)) from e
    url = str(r.url)
    rec["final_host"] = r.url.host
    if unavailable_reason(r) or r.status_code == 402:
        raise Stop("closed", "store_unavailable")
    if any(on_site(r.url.host, h) for h in PARKING_HOSTS):
        raise Stop("parked", "parking_host")
    if r.status_code != 200:
        raise Stop("unreachable", f"http_{r.status_code}")
    html, text, links = _html_of(c, rec, r, may_render=True)
    rec["pages"].append({"url": url[:300], "kind": "home"})
    note(rec, html, text, url[:300], name, known)
    if PARKED.search(text):
        raise Stop("parked", "parked_wording")
    if rec["closed_phrase"]:
        raise Stop("closed", "closed_wording")
    chosen = choose_links(url, links)
    for link, kind in chosen:
        _sub_page(c, rec, link, kind, name, known)
    if len(text) < THIN_TEXT and not chosen:
        raise Stop("empty", "no_visible_text")


def _sub_page(c: PoliteClient, rec: dict, link: str, kind: str, name: str, known) -> None:
    try:
        r = fetch(c, link)
        if r.status_code != 200:
            raise Skip(f"http_{r.status_code}")
        if not on_site(r.url.host, rec["final_host"]):
            raise Skip("off_site")
    except Skip as e:
        rec["skipped"].append({"url": link[:300], "kind": kind, "why": str(e)})
        return
    html, text, _ = _html_of(c, rec, r, may_render=rec["used_browser"])
    url = str(r.url)[:300]
    rec["pages"].append({"url": url, "kind": kind})
    note(rec, html, text, url, name, known)


def check(c: screen.ScreenClient, place: dict, known: screen_rules.KnownRoasters) -> dict:
    """One place's record."""
    rec: dict = {"id": place["id"], "outcome": "read", "why": None, "final_host": None, "pages": [],
                 "skipped": [], "used_browser": False, "needs_browser": False, "roast_phrases": [],
                 "serves_other": None, "closed_phrase": None, "sells_bags": None, "requests": 0, "texts": []}  # fmt: skip
    domain = registry.normalize_domain(place.get("domain") or "")
    c.max_requests = MAX_REQUESTS
    with c.track() as stats:
        try:
            if not registry.is_storefront_host(domain):
                raise Stop("refused", "not_own_site")
            _visit(c, domain, place.get("name") or "", known, rec)
        except Stop as e:
            rec["outcome"], rec["why"] = e.outcome, e.why
        except DeadlineReached:  # the request cap: what was read stands
            rec["why"] = "request_cap"
            rec["outcome"] = "read" if rec["pages"] else "unreachable"
        except Exception as e:  # noqa: BLE001 - one odd site must not end the run
            rec["outcome"], rec["why"] = "unreachable", f"error:{type(e).__name__}"
    rec["requests"] = stats.requests
    return rec


def done_ids(path: Path) -> set:
    ids = set()
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                ids.add(json.loads(line)["id"])
            except (ValueError, KeyError, TypeError):  # a line cut off by a stopped run
                continue
    return ids


def run(c: screen.ScreenClient, source: Path, out: Path, texts: Path | None = None) -> int:
    """Check every place in `source` not yet in `out`; the number checked."""
    known = screen_rules.KnownRoasters(r["name"] for r in registry.load_seed())
    done, n = done_ids(out), 0
    cut = out.exists() and out.stat().st_size > 0 and not out.read_bytes().endswith(b"\n")
    with out.open("a") as f:
        if cut:
            f.write("\n")
        for line in source.read_text().splitlines():
            if not line.strip():
                continue
            place = json.loads(line)
            if place["id"] in done:
                continue
            rec = check(c, place, known)
            pages = rec.pop("texts")
            if texts:
                with texts.open("a") as t:
                    t.write(json.dumps({"id": place["id"], "pages": pages}) + "\n")
            f.write(json.dumps(rec) + "\n")
            f.flush()
            done.add(place["id"])
            n += 1
    return n


def main(argv: list[str]) -> None:
    if len(argv) not in (2, 3):
        sys.exit("usage: site_check.py IN.jsonl OUT.jsonl [TEXT.jsonl]")
    with screen.client(retries=1, max_response_bytes=MAX_BYTES) as c:
        print(f"checked {run(c, *map(Path, argv))} places")


if __name__ == "__main__":
    main(sys.argv[1:])
