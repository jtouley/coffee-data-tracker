"""The origin, process and state pages and their hubs, rendered through site.build over a hand-made release."""

import csv
import json
import re
from collections import Counter
from html import unescape
from pathlib import Path
from urllib.parse import urldefrag, urljoin

import pytest

from coffeedata import browse, site

from . import sitedb
from .sitedb import coffees

ROOT = Path(__file__).resolve().parents[1]
SITE = "https://registry.coffee"
EVIL = '</script><script>alert(1)</script><img src=x onerror="alert(2)">'
KENYA = {"origin_country": "Kenya", "process": "washed"}
VIETNAM = {"origin_country": "Viet Nam", "origin_country_display": "Vietnam"}


def build(tmp_path: Path, rows: list[dict], **kwargs) -> Path:
    return site.build(sitedb.write(tmp_path / "coffee.duckdb", rows, **kwargs), tmp_path / "site").parent


def generated(out: Path) -> set[str]:
    """The addresses of the pages under /origins/ and /roasters/."""
    return {
        f"{p.parent.relative_to(out).as_posix()}/"
        for top in ("origins", "roasters")
        for p in (out / top).rglob("*")
        if p.name == "index.html"
    }


def html_of(out: Path, path: str) -> str:
    return (out / path / "index.html").read_text()


def tiles(html: str) -> list[str]:
    return re.findall(r'<div class="tile"><div class="n">([^<]*)</div>', html)


def jsonld(html: str) -> dict:
    (text,) = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    return json.loads(text)


@pytest.fixture(scope="module")
def release():
    """Two origins with coffees of their own, a third too small for a page, three states, and store text that tries to
    break out of the page."""
    ethiopia = [
        r | {"price_per_100g": 4.0 + i % 7, "process": ("natural", "washed", "other", None)[i % 4]}
        for i, r in enumerate(coffees(120, 40, origin_country="Ethiopia"))
    ]
    kenya = [
        r | {"price_per_100g": 7.0 + i % 3}
        for i, r in enumerate(coffees(35, 12, roaster_state="NC", **KENYA))
    ]
    rows = [
        *ethiopia,
        *kenya,
        *coffees(9, 9, **KENYA, in_stock=False, catalog_status="sold_out"),
        *coffees(30, 12, **KENYA | {"price_per_100g": 1.0}, is_blend=True),
        *coffees(19, 12, **VIETNAM),
        *coffees(7, 5, roaster_state="DC", price_per_100g=None),
        *coffees(9, 4, roaster_state="WY"),
    ]
    rows[0] |= {"title": EVIL, "roaster_name": f"Evil {EVIL}", "first_seen": "2026-12-14"}
    rows[1] |= {"catalog_status": "preorder"}
    rows[2] |= {"url": "javascript:alert(1)", "title": "Unsafe link"}
    return rows


@pytest.fixture(scope="module")
def built(release, tmp_path_factory):
    folder = tmp_path_factory.mktemp("browse")
    cities = {"r0-dc.example": f"Washington {EVIL}"}
    return build(folder, release, new=("r1-mi.example:1",), cities=cities)


def test_the_pages_a_release_supports(built):
    assert generated(built) == {
        "origins/",
        "origins/ethiopia/",
        "origins/ethiopia/natural/",
        "origins/ethiopia/washed/",
        "origins/kenya/",
        "origins/kenya/washed/",
        "roasters/",
        "roasters/district-of-columbia/",
        "roasters/michigan/",
        "roasters/north-carolina/",
    }
    hub = html_of(built, "origins/")
    assert "Vietnam" in hub and "origins/vietnam" not in hub  # named as too small for a page, not linked
    assert "Wyoming" in html_of(built, "roasters/")


@pytest.mark.parametrize(
    "rows, page",
    [
        (coffees(20, 10, **KENYA), True),
        (coffees(19, 10, **KENYA), False),
        (coffees(20, 9, **KENYA), False),
        (coffees(20, 10, **KENYA, catalog_status="preorder"), True),
        (coffees(20, 10, **KENYA, price_per_100g=None), True),
        (coffees(40, 10, **KENYA, is_blend=True), False),
        (coffees(40, 10, **KENYA, is_wholesale=True), False),
        (coffees(40, 10, **KENYA, in_stock=False, catalog_status="sold_out"), False),
        (coffees(40, 10, **KENYA, in_stock=False, catalog_status="archived"), False),
    ],
)
def test_an_origin_or_process_needs_enough_coffees_in_stock(tmp_path, rows, page):
    pages = generated(build(tmp_path, rows))

    assert (
        {"origins/", "origins/kenya/", "origins/kenya/washed/"} <= pages
        if page
        else not any(p.startswith("origins/") for p in pages)
    )


@pytest.mark.parametrize("process", ["other", None])
def test_no_page_for_a_process_that_names_nothing(tmp_path, process):
    out = build(tmp_path, coffees(40, 10, origin_country="Kenya", process=process))

    assert {p for p in generated(out) if p.startswith("origins/")} == {"origins/", "origins/kenya/"}


def test_a_state_needs_five_roasters_with_coffee_in_stock(tmp_path):
    out = build(
        tmp_path,
        [
            *coffees(5, 5, roaster_state="VT"),
            *coffees(4, 4, roaster_state="ME"),
            *coffees(9, 9, roaster_state="NH", in_stock=False, catalog_status="sold_out"),
            *coffees(9, 9, roaster_state="Ontario"),  # not a value the catalog's State filter offers
        ],
    )

    assert generated(out) == {"roasters/", "roasters/vermont/"}


def test_each_page_counts_its_own_rows_and_agrees_with_the_home_page(built, release):
    """Two origins' figures come from their own coffees, computed here from the rows, and are the ones the home page's
    chart shows for the same release."""
    home = (built / "index.html").read_text()
    shown = {}
    for origin in ("Ethiopia", "Kenya"):
        own = [r for r in release if r.get("origin_country") == origin and not r.get("is_blend")]
        stock = [r for r in own if r.get("in_stock", True)]
        sellers = len({r["roaster_id"] for r in stock})
        html = html_of(built, f"origins/{origin.lower()}/")
        assert tiles(html)[:2] == [str(len(stock)), str(sellers)]
        assert tiles(html)[3] == str(len(own) - len(stock))
        washed = sum(r["process"] == "washed" for r in stock)
        assert re.search(rf">Washed</a>.*?</th><td class=\"num\">{washed}</td>", html)
        assert f"{origin}: {len(stock)} coffees in stock" in home
        shown[origin] = tiles(html), washed
    assert shown["Ethiopia"][0] != shown["Kenya"][0] and shown["Ethiopia"][1] != shown["Kenya"][1]


def test_a_states_counts_are_the_catalogs_under_the_same_state_filter(built):
    data = json.loads((built / "catalog" / "catalog.json").read_text())
    cols = data["columns"]
    rows = [dict(zip(cols, r, strict=True)) for r in data["rows"]]
    for code in ("MI", "NC", "DC"):
        stock = [r for r in rows if r["roaster_state"] == code and r["in_stock"]]
        html = html_of(built, f"roasters/{browse.slugify(site.STATE_TITLES[code])}/")
        assert tiles(html)[:2] == [str(len({r["roaster_id"] for r in stock})), str(len(stock))]


def test_no_page_gives_a_median_or_compares_prices(built):
    """The price per 100 g is each coffee's cheapest bag, often a bulk one (#387): it stays in a coffee's own row, with
    the catalog page's words for it, and no page sums it up, in its text or its structured data."""
    label = "$/100 g is each coffee’s cheapest bag by weight, often the largest bag."
    assert label in html_of(built, "catalog/")
    for path in generated(built):
        html = unescape(html_of(built, path)).replace("\xa0", " ")
        rows = path.startswith("origins/") and path != "origins/"
        assert (label in html) == rows
        rest = html.replace(label, "").replace(">$/100 g</th>", "")
        assert not re.search(r"\$ ?\d|/100 g|per 100 g|median|middle half|average|cheapest", rest, re.I), path


def test_descriptions_give_counts_and_the_date_and_titles_give_neither(built):
    """A search result keeps an old title, so a count there would read as today's stock."""
    seen = Counter()
    for path in generated(built):
        html = html_of(built, path)
        (title,) = re.findall(r"<title>(.*?)</title>", html)
        (description,) = re.findall(r'<meta name="description" content="(.*?)">', html)
        (heading,) = re.findall(r"<h1[^>]*>(.*?)</h1>", html)
        seen.update([title, description, heading])
        assert not re.search(r"\d|\$", title)
        assert re.search(r"\d+ (single-origin|coffees)", description)
        assert "as of December 14, 2026." in description and "$" not in description
        assert f'<link rel="canonical" href="{SITE}/{path}">' in html
        assert "It’s a sample, not a census" in html
    assert set(seen.values()) == {1}


def test_structured_data_names_the_page_and_its_place(built):
    for path in generated(built):
        doc = jsonld(html_of(built, path))
        assert doc["@type"] == "CollectionPage" and doc["url"] == f"{SITE}/{path}"
        assert doc["dateModified"] == sitedb.RELEASE["release_run_date"]
        crumbs = doc["breadcrumb"]["itemListElement"]
        assert [c["position"] for c in crumbs] == list(range(1, len(crumbs) + 1))
        assert crumbs[0]["item"] == f"{SITE}/" and crumbs[-1]["item"] == f"{SITE}/{path}"
    listed = jsonld(html_of(built, "roasters/"))["mainEntity"]["itemListElement"]
    assert [i["url"] for i in listed] == [
        f"{SITE}/roasters/{s}/" for s in ("district-of-columbia", "michigan", "north-carolina")
    ]


def test_store_text_and_links_stay_text(built, tmp_path):
    for path in (
        "origins/ethiopia/",
        "origins/ethiopia/natural/",
        "roasters/michigan/",
        "roasters/district-of-columbia/",
    ):
        html = html_of(built, path)
        assert "alert(1)" in html  # it is there, as text
        assert "<script>alert" not in html and "<img src=x" not in html and "javascript:" not in html
        assert len(re.findall(r"<script\b", html)) == 2  # the JSON-LD and the theme button's, no other
    assert re.search(r'<th scope="row">Unsafe link<', html_of(built, "origins/ethiopia/"))
    # The structured data too: a name that closes the tag is still one JSON document, saying that name.
    evil = build(tmp_path, coffees(30, 10, origin_country="Kenya", origin_country_display=EVIL))
    html = html_of(evil, "origins/kenya/")
    assert jsonld(html)["about"]["name"] == EVIL
    assert "<script>alert" not in html and len(re.findall(r"<script\b", html)) == 2


@pytest.mark.parametrize("url", ["https://[shop.example/x", "https://shop\u2100.example/x"])
def test_a_malformed_store_link_never_stops_the_build(tmp_path, url):
    """site.safe_url and dbt's filter let these through, and urlsplit raises on them."""
    rows = coffees(30, 10, origin_country="Kenya")
    rows[0]["url"] = url
    html = html_of(build(tmp_path, rows), "roasters/michigan/")
    assert "https://r0-mi.example/?" in html  # the roaster's other links still name its store


def test_the_origins_hub_counts_only_countries_with_a_coffee_in_stock(tmp_path):
    rows = coffees(30, 10, origin_country="Kenya") + coffees(
        3, 3, origin_country="Malaysia", in_stock=False, catalog_status="sold_out"
    )
    assert "in 1 origin countries" in html_of(build(tmp_path, rows), "origins/")


def test_links_out_carry_the_referral_and_links_in_reach_a_page(built):
    """Every link on every page of the site goes to a file this build wrote; every coffee and roaster link is the
    store's own, tagged as the catalog tags it."""
    linked = set()
    for page in built.rglob("index.html"):
        here = f"{SITE}/{page.parent.relative_to(built).as_posix()}/".replace("/./", "/")
        for tag, href in re.findall(r'(<a\b[^>]*href="([^"]*)"[^>]*>)', page.read_text()):
            href = urldefrag(urljoin(here, unescape(href)))[0]
            if ".example/" in href:
                assert "utm_source=registry.coffee&utm_medium=referral" in href and 'rel="noopener"' in tag
            if href.startswith(SITE + "/"):
                path = href.removeprefix(SITE + "/")
                target = built / path
                assert (target / "index.html").is_file() or target.is_file(), (here, href)
                linked.add(path)
    assert generated(built) - {"origins/", "roasters/"} <= linked


def test_the_sitemap_lists_exactly_the_pages_on_disk(built):
    locs = re.findall(r"<loc>(.*?)</loc>", (built / "sitemap.xml").read_text())
    written = {p.parent.relative_to(built).as_posix() for p in built.rglob("index.html")}

    assert len(locs) == len(set(locs))
    assert {loc.removeprefix(SITE + "/") for loc in locs} == {"" if p == "." else f"{p}/" for p in written}


def test_a_page_below_its_threshold_goes_with_its_links(tmp_path):
    many = [*coffees(40, 12, **KENYA), *coffees(40, 12, origin_country="Peru", process="washed")]
    assert "origins/peru/washed/" in generated(build(tmp_path, many))

    out = build(tmp_path, many[:41])

    assert generated(out) == {
        "origins/",
        "origins/kenya/",
        "origins/kenya/washed/",
        "roasters/",
        "roasters/michigan/",
    }
    assert not (out / "origins" / "peru").exists()
    assert not any("origins/peru" in p.read_text() for p in out.rglob("*.html"))
    assert "peru" not in (out / "sitemap.xml").read_text()
    # A build with no release to date the pages by has none of them.
    nothing = build(tmp_path, many, release={})
    assert not (nothing / "origins").exists() and not (nothing / "roasters").exists()


def test_a_long_table_shows_the_newest_first_and_says_so(tmp_path):
    n = browse.MAX_COFFEES + 5
    old = coffees(n, 12, **KENYA, price_per_100g=1.0)
    new = coffees(12, 12, **KENYA, price_per_100g=9.0, first_seen="2026-12-07")
    html = html_of(build(tmp_path, [*old, *new]), "origins/kenya/")

    assert (
        f"{browse.MAX_COFFEES} of {n + 12}, the newest to the registry first, then by roaster A to Z." in html
    )
    prices = re.findall(r'<td class="num">([\d.]+)</td></tr>', html.split("Coffees in stock</h2>")[1])
    assert prices == ["9.00"] * 12 + ["1.00"] * (browse.MAX_COFFEES - 12)
    names = re.findall(r'<span class="sub">([^·]+) ·', html)[:12]
    assert names == sorted(names)


def test_every_country_and_state_has_an_address_of_its_own():
    with (ROOT / "dbt/seeds/iso_3166_1.csv").open(newline="") as f:
        iso = {r["alpha2"]: r["iso_short_name"] for r in csv.DictReader(f)}
    slugs = [browse.origin_slug(name) for name in iso.values()]
    assert len(set(slugs)) == len(slugs) == len(iso)
    assert all(re.fullmatch(r"[a-z]+(-[a-z]+)*", s) for s in slugs)
    assert not set(slugs) & set(browse.PROCESSES)
    # A common name the site shows is the address, so what people look for matches; and it names a real country.
    with (ROOT / "dbt/seeds/origin_display_name.csv").open(newline="") as f:
        for r in csv.DictReader(f):
            assert browse.origin_slug(iso[r["alpha2"]]) == browse.slugify(r["display_name"])
    assert set(browse.ORIGIN_SLUGS) <= set(iso.values())
    states = [browse.slugify(name) for name in site.STATE_TITLES.values()]
    assert len(set(states)) == len(states) and "west-virginia" in states


def test_two_pages_at_one_address_fail_the_build(tmp_path):
    clash = [*coffees(20, 10, origin_country="Réunion"), *coffees(20, 10, origin_country="Reunion")]

    with pytest.raises(ValueError, match="origins/reunion/"):
        build(tmp_path, clash)


@pytest.mark.parametrize(
    "part, whole, said",
    [
        (0, 5, "0%"),
        (0, 0, "0%"),
        (1, 1000, "under 1%"),
        (1, 8, "13%"),
        (999, 1000, "over 99%"),
        (7, 7, "100%"),
    ],
)
def test_percent_never_rounds_something_to_nothing_or_a_part_to_all(part, whole, said):
    assert browse.percent(part, whole) == said
