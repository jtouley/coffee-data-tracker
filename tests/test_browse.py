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
EVIL_FLAVOR = f"flavors/plum-{browse.slugify(EVIL)}/"
EVIL_CITY = f"roasters/michigan/detroit-{browse.slugify(EVIL)}/"
KENYA = {"origin_country": "Kenya", "process": "washed"}
VIETNAM = {"origin_country": "Viet Nam", "origin_country_display": "Vietnam"}


def build(tmp_path: Path, rows: list[dict], **kwargs) -> Path:
    tmp_path.mkdir(exist_ok=True)
    return site.build(sitedb.write(tmp_path / "coffee.duckdb", rows, **kwargs), tmp_path / "site").parent


def generated(out: Path) -> set[str]:
    """The addresses of the pages browse.py writes."""
    return {
        f"{p.parent.relative_to(out).as_posix()}/"
        for top in browse.FOLDERS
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
        r
        | {
            "price_per_100g": 4.0 + i % 7,
            "process": ("natural", "washed", "other", None)[i % 4],
            "roast_level": "dark",
            "is_decaf": i < 60,
            "tasting_notes": ["peach", "clean", f"plum {EVIL}"],
        }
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
    for r in rows[
        0:120:40
    ]:  # every coffee of these two roasters, so whichever is drawn for a long table shows it
        r |= {"title": EVIL, "roaster_name": f"Evil {EVIL}"}
    for r in rows[2:120:40]:
        r |= {"url": "javascript:alert(1)", "title": "Unsafe link"}
    rows[1] |= {"catalog_status": "preorder"}
    return rows


@pytest.fixture(scope="module")
def browse_site(release, tmp_path_factory):
    folder = tmp_path_factory.mktemp("browse")
    cities = {"r0-dc.example": f"Washington {EVIL}"}
    cities |= {f"r{i}-mi.example": f"Detroit {EVIL}" for i in range(6)}
    return build(folder, release, new=("r1-mi.example:1",), cities=cities)


def test_the_pages_a_release_supports(browse_site):
    assert generated(browse_site) == {
        "origins/",
        "origins/ethiopia/",
        "origins/ethiopia/natural/",
        "origins/ethiopia/washed/",
        "origins/kenya/",
        "origins/kenya/washed/",
        "processes/",
        "processes/natural/",
        "processes/washed/",
        "roasts/",
        "roasts/dark/",
        "flavors/",  # and none for "clean", which every coffee with notes here has
        "flavors/peach/",
        EVIL_FLAVOR,
        "roasters/",
        "roasters/district-of-columbia/",
        "roasters/michigan/",
        EVIL_CITY,
        "roasters/north-carolina/",
    }
    hub = html_of(browse_site, "origins/")
    assert "Vietnam" in hub and "origins/vietnam" not in hub  # named as too small for a page, not linked
    assert "Wyoming" in html_of(browse_site, "roasters/")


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


def test_each_page_counts_its_own_rows_and_agrees_with_the_home_page(browse_site, release):
    """Two origins' figures come from their own coffees, computed here from the rows, and are the ones the home page's
    chart shows for the same release."""
    home = (browse_site / "index.html").read_text()
    shown = {}
    for origin in ("Ethiopia", "Kenya"):
        own = [r for r in release if r.get("origin_country") == origin and not r.get("is_blend")]
        stock = [r for r in own if r.get("in_stock", True)]
        sellers = len({r["roaster_id"] for r in stock})
        html = html_of(browse_site, f"origins/{origin.lower()}/")
        assert tiles(html)[:2] == [str(len(stock)), str(sellers)]
        assert tiles(html)[2] == str(len(own) - len(stock))
        washed = sum(r["process"] == "washed" for r in stock)
        assert re.search(rf">Washed</a>.*?</th><td class=\"num\">{washed}</td>", html)
        assert f"{origin}: {len(stock)} coffees in stock" in home
        shown[origin] = tiles(html), washed
    assert shown["Ethiopia"][0] != shown["Kenya"][0] and shown["Ethiopia"][1] != shown["Kenya"][1]


def test_a_states_counts_are_the_catalogs_under_the_same_state_filter(browse_site):
    data = json.loads((browse_site / "catalog" / "catalog.json").read_text())
    cols = data["columns"]
    rows = [dict(zip(cols, r, strict=True)) for r in data["rows"]]
    for code in ("MI", "NC", "DC"):
        stock = [r for r in rows if r["roaster_state"] == code and r["in_stock"]]
        html = html_of(browse_site, f"roasters/{browse.slugify(site.STATE_TITLES[code])}/")
        assert tiles(html)[:2] == [str(len({r["roaster_id"] for r in stock})), str(len(stock))]


def test_no_page_gives_a_median_or_compares_prices(browse_site):
    """The price per 100 g is each coffee's cheapest bag, often a bulk one (#387): it stays in a coffee's own row, with
    the catalog page's words for it, and no page sums it up, in its text or its structured data."""
    label = "$/100 g is each coffee’s cheapest bag by weight, often the largest bag."
    assert label in html_of(browse_site, "catalog/")
    for path in generated(browse_site):
        html = unescape(html_of(browse_site, path)).replace("\xa0", " ")
        rows = not path.startswith("roasters/") and path.count("/") > 1
        assert (label in html) == rows
        rest = html.replace(label, "").replace(">$/100 g</th>", "")
        assert not re.search(r"\$ ?\d|/100 g|per 100 g|median|middle half|average|cheapest", rest, re.I), path


def test_descriptions_give_counts_and_the_date_and_titles_give_neither(browse_site):
    """A search result keeps an old title, so a count there would read as today's stock."""
    seen = Counter()
    for path in generated(browse_site):
        html = html_of(browse_site, path)
        (title,) = re.findall(r"<title>(.*?)</title>", html)
        (description,) = re.findall(r'<meta name="description" content="(.*?)">', html)
        (heading,) = re.findall(r"<h1[^>]*>(.*?)</h1>", html)
        seen.update([title, description, heading])
        assert not re.search(r"\d|\$", unescape(title).replace(EVIL, ""))
        assert "alert" in path or len(unescape(description)) <= 165, (path, description)
        assert not path.startswith("roasters/") or path == "roasters/" or "we can read so far" in description
        assert re.search(r"\d+ (single-origin|coffees|decaf)", description)
        assert "as of December 14, 2026." in description and "$" not in description
        assert f'<link rel="canonical" href="{SITE}/{path}">' in html
        assert "It’s a sample, not a census" in html
    assert set(seen.values()) == {1}


def test_structured_data_names_the_page_and_its_place(browse_site):
    for path in generated(browse_site):
        doc = jsonld(html_of(browse_site, path))
        assert doc["@type"] == "CollectionPage" and doc["url"] == f"{SITE}/{path}"
        assert doc["dateModified"] == sitedb.RELEASE["release_run_date"]
        crumbs = doc["breadcrumb"]["itemListElement"]
        assert [c["position"] for c in crumbs] == list(range(1, len(crumbs) + 1))
        assert crumbs[0]["item"] == f"{SITE}/" and crumbs[-1]["item"] == f"{SITE}/{path}"
    listed = jsonld(html_of(browse_site, "roasters/"))["mainEntity"]["itemListElement"]
    assert [i["url"] for i in listed] == [
        f"{SITE}/roasters/{s}/" for s in ("district-of-columbia", "michigan", "north-carolina")
    ]


def test_store_text_and_links_stay_text(browse_site, tmp_path):
    for path in (
        "origins/ethiopia/",
        "origins/ethiopia/natural/",
        "roasters/michigan/",
        "roasters/district-of-columbia/",
        EVIL_CITY,
        "flavors/",
        EVIL_FLAVOR,
        "roasts/dark/",
    ):
        html = html_of(browse_site, path)
        assert "alert(1)" in html  # it is there, as text
        assert "<script>alert" not in html and "<img src=x" not in html and "javascript:" not in html
        assert len(re.findall(r"<script\b", html)) == 2  # the JSON-LD and the theme button's, no other
    assert re.search(r'<th scope="row">Unsafe link<', html_of(browse_site, "origins/ethiopia/"))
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


def test_links_out_carry_the_referral_and_links_in_reach_a_page(browse_site):
    """Every link on every page of the site goes to a file this build wrote; every coffee and roaster link is the
    store's own, tagged as the catalog tags it."""
    from urllib.parse import urlsplit

    linked = set()
    for page in browse_site.rglob("index.html"):
        here = f"{SITE}/{page.parent.relative_to(browse_site).as_posix()}/".replace("/./", "/")
        for tag, href in re.findall(r'(<a\b[^>]*href="([^"]*)"[^>]*>)', page.read_text()):
            href = urldefrag(urljoin(here, unescape(href)))[0]
            if ".example/" in href:
                assert "utm_source=registry.coffee&utm_medium=referral" in href and 'rel="noopener"' in tag
            if href.startswith(SITE + "/"):
                path = urlsplit(href).path.lstrip("/")
                target = browse_site / path
                assert (target / "index.html").is_file() or target.is_file(), (here, href)
                linked.add(path)
    assert generated(browse_site) - {"origins/", "roasters/"} <= linked


def test_the_sitemap_lists_exactly_the_pages_on_disk(browse_site):
    locs = re.findall(r"<loc>(.*?)</loc>", (browse_site / "sitemap.xml").read_text())
    written = {p.parent.relative_to(browse_site).as_posix() for p in browse_site.rglob("index.html")}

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
        "processes/",
        "processes/washed/",
        "roasters/",
        "roasters/michigan/",
    }
    assert not (out / "origins" / "peru").exists()
    assert not any("origins/peru" in p.read_text() for p in out.rglob("*.html"))
    assert "peru" not in (out / "sitemap.xml").read_text()
    # A build with no release to date the pages by has none of them.
    nothing = build(tmp_path, many, release={})
    assert not (nothing / "origins").exists() and not (nothing / "roasters").exists()


def test_a_long_table_is_a_fair_draw_shown_a_to_z(tmp_path):
    """Coffees the registry has only just seen get no better place: they may be new only to the crawler."""
    n = browse.MAX_COFFEES
    # One roaster with a long catalog, all just seen, against many roasters with one coffee each.
    many = [
        r | {"coffee_id": f"m{i}"} for i, r in enumerate(coffees(n + 40, 1, **KENYA, first_seen="2026-12-14"))
    ]
    others = [
        r
        | {
            "coffee_id": f"o{i}",
            "url": f"https://s{i}.example/x",
            "title": f"Lot {i}",
            "roaster_id": f"s{i}.example",
        }
        for i, r in enumerate(coffees(n + 30, 1, **KENYA))
    ]
    many = [r | {"url": f"https://m.example/{r['coffee_id']}", "title": r["coffee_id"]} for r in many]
    html = html_of(build(tmp_path / "a", [*many, *others]), "origins/kenya/")

    assert f"{n} of {2 * n + 70}, picked at random for this release with as many roasters as fit" in html
    names = re.findall(r'<span class="sub">([^·<]+) ·', html)
    assert len(names) == n == len(set(names)) and names == sorted(names)
    # The same release again, its rows in another order.
    assert html == html_of(build(tmp_path / "b", [*others, *many]), "origins/kenya/")
    later = {**sitedb.RELEASE, "release_run_date": "2026-12-21"}
    assert names != re.findall(
        r'<span class="sub">([^·<]+) ·',
        html_of(build(tmp_path / "c", [*many, *others], release=later), "origins/kenya/"),
    )


def test_no_page_calls_a_coffee_or_roaster_new(browse_site):
    for path in generated(browse_site):
        main = html_of(browse_site, path).split("<main>")[1].split("</main>")[0]
        assert not re.search(
            r"\bnew(est|ly)?\b(?! hampshire| mexico| york| jersey| guinea)",
            main,
            re.I,
        ), path


def test_state_pages_say_beside_the_count_that_it_is_partial(browse_site):
    for path, place in (("roasters/michigan/", "Michigan"), ("roasters/", "a state")):
        top = html_of(browse_site, path).split('<div class="tiles">')[0].split("<section>")[0]
        assert f"so far, not every roaster in {place}" in top


def test_added_roasters_reach_the_pages_hub_and_sitemap_by_themselves(tmp_path):
    """Only the release differs between these builds: one state gains roasters and another gets its first page."""
    before = coffees(30, 10, origin_country="Kenya")
    more = [
        r | {"roaster_id": f"added{i}.example"} for i, r in enumerate(coffees(4, 4, origin_country="Kenya"))
    ]
    ohio = coffees(12, 6, origin_country="Kenya", roaster_state="OH")
    out = build(tmp_path / "before", before)
    assert "from 10 Michigan roasters" in html_of(out, "roasters/michigan/")
    assert "roasters/ohio/" not in generated(out)
    out = build(tmp_path / "after", before + more + ohio)
    page = html_of(out, "roasters/michigan/")
    assert "from 14 Michigan roasters" in page and "All 14 roasters" in page and "ADDED3" in page
    hub = html_of(out, "roasters/")
    assert "from 20 US roasters" in hub and 'href="../roasters/ohio/"' in hub
    assert f"{SITE}/roasters/ohio/" in (out / "sitemap.xml").read_text()
    assert "from 20 US roasters" in html_of(out, "origins/kenya/")


def flavored(n: int, sellers: int, *notes: str, **kwargs) -> list[dict]:
    return [r | {"tasting_notes": list(notes)} for r in coffees(n, sellers, **kwargs)]


def test_a_flavor_needs_many_coffees_and_one_spelling(tmp_path):
    n, sellers = browse.MIN_FLAVOR
    rows = [
        *flavored(n - 20, sellers, "peach", "peach", "clean"),  # twice on one coffee counts once
        *flavored(20, 5, "Peach", roaster_state="OH"),
        *flavored(n - 1, sellers, "plum", roaster_state="NC"),
        *flavored(n + 9, sellers - 1, "lime", roaster_state="PA"),
        *flavored(9, 9, "peach", roaster_state="NY", in_stock=False, catalog_status="sold_out"),
        *flavored(n - 1, sellers, "baker's chocolate", roaster_state="VT"),  # each too few on its own
        *flavored(9, 9, "bakers chocolate", roaster_state="ME"),
        *flavored(n, sellers, "dark chocolate", roaster_state="NH"),
    ]
    out = build(tmp_path, rows)

    assert {p for p in generated(out) if p.startswith("flavors/")} == {
        "flavors/", "flavors/peach/", "flavors/bakers-chocolate/", "flavors/dark-chocolate/",
    }  # fmt: skip
    chocolate = html_of(out, "flavors/bakers-chocolate/")
    assert "Coffee with baker's chocolate notes</h1>" in unescape(chocolate)
    assert 'href="../../flavors/dark-chocolate/">Dark chocolate<' in chocolate.split("Keep looking")[1]
    html = html_of(out, "flavors/peach/")
    assert tiles(html) == [str(n), str(sellers + 5), "9"]
    assert "Coffee with peach notes</h1>" in html


def test_flavors_decaf_processes_and_roasts_count_their_own_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(browse, "DECAF_PAGES", True)
    peach = flavored(
        120, 40, "peach", "jasmine", origin_country="Ethiopia", process="washed", roast_level="light"
    )
    decaf = coffees(30, 15, origin_country="Colombia", is_decaf=True, roast_level="dark", roaster_state="OH")
    blend = coffees(25, 12, is_blend=True, is_decaf=True, process="washed", roaster_state="NC")
    out = build(tmp_path, [*peach, *decaf, *blend])

    assert {p for p in generated(out) if not p.startswith(("origins/", "roasters/"))} == {
        "processes/", "processes/washed/", "roasts/", "roasts/light/", "roasts/dark/",
        "flavors/", "flavors/jasmine/", "flavors/peach/", "decaf/", "decaf/colombia/",
    }  # fmt: skip
    assert tiles(html_of(out, "decaf/"))[:2] == ["55", "27"]  # blends included
    assert tiles(html_of(out, "decaf/colombia/"))[:2] == ["30", "15"]
    assert tiles(html_of(out, "processes/washed/"))[:2] == ["120", "40"]  # single origins only
    assert tiles(html_of(out, "roasts/dark/"))[:2] == ["30", "15"]
    also = html_of(out, "flavors/peach/").split("Also in their tasting notes")[1].split("</section>")[0]
    assert "Jasmine" in also and "Peach" not in also
    assert 'href="../../decaf/colombia/"' in html_of(out, "origins/colombia/")
    small = build(
        tmp_path / "later", [*coffees(20, 10, origin_country="Colombia", is_decaf=True)[:19], *peach]
    )
    assert not (small / "decaf").exists()


def test_pages_say_what_a_process_or_roast_groups(tmp_path):
    """extract.py counts wet-hulled as honey and medium-dark as dark: a page says so, and Indonesia has no honey page."""
    out = build(
        tmp_path,
        [
            *coffees(30, 15, origin_country="Indonesia", process="honey", roast_level="dark"),
            *coffees(
                25, 12, origin_country="Kenya", process="honey", roast_level="light", roaster_state="OH"
            ),
        ],
    )
    pages = generated(out)
    assert "origins/kenya/honey/" in pages and "origins/indonesia/" in pages
    assert "origins/indonesia/honey/" not in pages
    assert (
        "indonesia/honey/" not in "".join(html_of(out, p) for p in pages) + (out / "sitemap.xml").read_text()
    )
    for path in ("origins/kenya/honey/", "processes/honey/"):
        assert browse.GROUPED["honey"] in html_of(out, path)
    assert "medium-dark" in html_of(out, "roasts/dark/") and "light-medium" in html_of(out, "roasts/light/")
    assert "All roasters with coffee in stock" in html_of(out, "roasters/")


def test_decaf_pages_are_held_back_and_removed(tmp_path, monkeypatch):
    """Off until is_decaf is right (#401, #402): no page, link or sitemap entry, and an earlier build's are deleted."""
    rows = coffees(30, 15, origin_country="Colombia", is_decaf=True)
    with monkeypatch.context() as m:
        m.setattr(browse, "DECAF_PAGES", True)
        assert (build(tmp_path, rows) / "decaf" / "colombia" / "index.html").exists()
    out = build(tmp_path, rows)
    assert not (out / "decaf").exists()
    assert "/decaf/" not in (out / "sitemap.xml").read_text()
    for path in ("", "catalog/", "origins/", "origins/colombia/"):
        assert "decaf/" not in html_of(out, path)


def test_flavor_shares_are_of_the_coffees_with_notes(tmp_path):
    rows = [
        *flavored(100, 30, "peach", roast_level="dark"),
        *coffees(300, 30, roaster_state="OH", roast_level="dark"),
    ]
    html = html_of(build(tmp_path, rows), "roasts/dark/")
    assert "100 of the 400 coffees in stock (25%) have tasting notes." in html
    assert re.search(r'>Peach</a>.*?<td class="num">100</td><td class="num">100%</td>', html)


def test_a_missing_note_is_skipped():
    noted = [
        {"tasting_notes": [None, "", "peach"], "coffee_id": str(i), "roaster_id": str(i), "in_stock": True}
        for i in range(100)
    ]
    pages = browse.Pages([])
    pages.noted = noted
    assert list(pages._flavors()) == ["peach"]


def test_the_new_york_city_page_gives_the_search_the_catalog_reads_as_the_city(tmp_path):
    rows = coffees(12, 12, roaster_state="NY")
    cities = {r["roaster_id"]: "New York" if i < 5 else "Buffalo" for i, r in enumerate(rows)}
    out = build(tmp_path, rows, cities=cities)
    assert 'href="../../../catalog/?state=NY&amp;q=New+York+City"' in html_of(
        out, "roasters/new-york/new-york/"
    )
    assert 'href="../../../catalog/?state=NY&amp;q=Buffalo"' in html_of(out, "roasters/new-york/buffalo/")


def test_a_city_keeps_its_page_when_a_roaster_sells_out_and_has_none_with_most_of_a_state(tmp_path):
    rows = coffees(12, 12, roaster_state="OH")
    rows[0] |= {"in_stock": False, "catalog_status": "sold_out"}
    cities = {r["roaster_id"]: "Columbus" if i < 5 else None for i, r in enumerate(rows)}
    dc = coffees(7, 7, roaster_state="DC")
    cities |= {r["roaster_id"]: "Washington" if i else "Takoma" for i, r in enumerate(dc)}
    pages = generated(build(tmp_path, [*rows, *dc], cities=cities))
    assert "roasters/ohio/columbus/" in pages
    assert not any(p.startswith("roasters/district-of-columbia/w") for p in pages)


def test_a_city_has_a_page_unless_it_is_the_whole_state(tmp_path):
    ohio = coffees(12, 12, roaster_state="OH")
    dc = coffees(6, 6, roaster_state="DC")
    cities = {
        r["roaster_id"]: "Columbus" if i < 5 else "Akron" if i < 9 else None for i, r in enumerate(ohio)
    }
    cities |= {r["roaster_id"]: "Washington" for r in dc}
    out = build(tmp_path, [*ohio, *dc], cities=cities)

    assert {p for p in generated(out) if p.startswith("roasters/")} == {
        "roasters/", "roasters/ohio/", "roasters/ohio/columbus/", "roasters/district-of-columbia/",
    }  # fmt: skip
    html = html_of(out, "roasters/ohio/columbus/")
    assert tiles(html)[:2] == ["5", "5"] and "not every roaster in Columbus, Ohio" in html
    assert [c["name"] for c in jsonld(html)["breadcrumb"]["itemListElement"]][1:] == [
        "Roasters",
        "Ohio",
        "Columbus",
    ]
    assert 'href="../../roasters/ohio/columbus/"' in html_of(out, "roasters/ohio/")
    assert ">City</th>" in html_of(out, "roasters/ohio/") and ">City</th>" not in html


def test_every_country_and_state_has_an_address_of_its_own():
    with (ROOT / "config/seeds/iso_3166_1.csv").open(newline="") as f:
        iso = {r["alpha2"]: r["iso_short_name"] for r in csv.DictReader(f)}
    slugs = [browse.origin_slug(name) for name in iso.values()]
    assert len(set(slugs)) == len(slugs) == len(iso)
    assert all(re.fullmatch(r"[a-z]+(-[a-z]+)*", s) for s in slugs)
    assert not set(slugs) & set(browse.PROCESSES)
    # A common name the site shows is the address, so what people look for matches; and it names a real country.
    with (ROOT / "config/seeds/origin_display_name.csv").open(newline="") as f:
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


def test_browse_pages_deep_link_into_pre_filtered_catalog(browse_site):
    assert 'href="../../catalog/?origin=Ethiopia"' in html_of(browse_site, "origins/ethiopia/")
    assert 'href="../../../catalog/?origin=Ethiopia&amp;process=natural"' in html_of(
        browse_site, "origins/ethiopia/natural/"
    )
    assert 'href="../../catalog/?process=washed"' in html_of(browse_site, "processes/washed/")
    assert 'href="../../catalog/?q=peach"' in html_of(browse_site, "flavors/peach/")
    assert 'href="../../catalog/?state=MI"' in html_of(browse_site, "roasters/michigan/")
    assert 'href="../../catalog/"' in html_of(browse_site, "roasts/dark/")


def test_nav_marks_exact_hub_vs_active_section(browse_site):
    assert 'href="../origins/" aria-current="page"' in html_of(browse_site, "origins/")
    assert 'href="../../origins/" aria-current="true"' in html_of(browse_site, "origins/ethiopia/")
    assert 'href="../roasters/" aria-current="page"' in html_of(browse_site, "roasters/")
    assert 'href="../../roasters/" aria-current="true"' in html_of(browse_site, "roasters/michigan/")
    assert 'href="../../research/coffee-price-index/" aria-current="page"' in html_of(
        browse_site, "research/coffee-price-index/"
    )
    assert 'href="../../research/coffee-price-index/" aria-current="true"' in html_of(
        browse_site, "research/cost-per-espresso/"
    )


def test_404_page_has_root_relative_recovery_links_and_stays_out_of_sitemap(browse_site, tmp_path):
    html = (browse_site / "404.html").read_text()
    assert "<title>Page not found · registry.coffee</title>" in html
    assert '<h1 class="serif">Page not found</h1>' in html
    assert '<meta name="robots" content="noindex">' in html
    assert "<main>" in html and "404" not in html.split("<main>")[1]
    for href in ('href="/"', 'href="/catalog/"', 'href="/origins/"', 'href="/roasters/"'):
        assert href in html
    for href in re.findall(r'href="(/[^"]*)"', html):
        target = browse_site / href.lstrip("/")
        assert (target / "index.html").is_file() or target.is_file(), href
    assert "404.html" not in (browse_site / "sitemap.xml").read_text()
    # A thin release omits hubs that were not built.
    thin = build(tmp_path / "thin", coffees(3, 2, origin_country="Kenya"))
    thin_404 = (thin / "404.html").read_text()
    assert 'href="/catalog/"' in thin_404 and 'href="/origins/"' not in thin_404


def test_browse_and_research_pages_emit_usage_beacons_and_click_out_markers(tmp_path, monkeypatch):
    collector = "https://registry-coffee-usage-123456789012.us-central1.run.app"
    monkeypatch.setattr("coffeedata.beacon.collector_url", lambda *a, **kw: collector)
    out = build(
        tmp_path,
        [
            *coffees(35, 12, origin_country="Ethiopia", process="washed", price_per_100g=5.0),
            *coffees(35, 12, origin_country="Kenya", process="washed", price_per_100g=7.0),
        ],
    )
    origin_html = html_of(out, "origins/ethiopia/")
    roaster_html = html_of(out, "roasters/michigan/")
    report_html = html_of(out, "research/coffee-price-index/")
    assert '"surface": "browse"' in origin_html and f'"url": "{collector}/e"' in origin_html
    assert f"connect-src 'self' {collector};" in origin_html
    assert "data-out data-roaster=" in origin_html and "data-coffee=" in origin_html
    assert "data-out data-roaster=" in roaster_html
    assert '"surface": "research"' in report_html and f'"url": "{collector}/e"' in report_html
    assert f"connect-src 'self' {collector};" in report_html
    assert "<main>" in (out / "index.html").read_text()
