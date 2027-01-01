"""The price reports: which coffees count, when a report exists, and where it is linked from."""

import json
import re
from statistics import median
from xml.etree import ElementTree

import pytest

from coffeedata import research, site

from . import sitedb

SITE = "https://registry.coffee"
RELEASE = {"release_run_date": "2026-12-14", "release_build_id": "test-release"}
SLUGS = ("coffee-price-index", "cost-per-espresso", "ethiopia-vs-kenya")


def rows():
    return [
        dict(
            coffee_id=f"{country}-{i}",
            roaster_id=str(i % 5),
            origin_iso=country,
            listed=True,
            single_origin=True,
            in_stock=True,
            price_per_100g=price,
            title="Private draft",
        )
        for country, price in [("Ethiopia", 4), ("Kenya", 6)]
        for i in range(30)
    ]


def render(out, catalog, release=RELEASE):
    return research.write(out, release, catalog, site.links("", SITE), site.environment())


def html_of(out, slug):
    return (out / "research" / slug / "index.html").read_text()


def test_only_written_pages_enter_the_sitemap(tmp_path):
    dates = render(tmp_path, rows())

    xml = site.sitemap_xml(SITE, dates | {"draft/": "2026-12-14"}, (*site.PAGES, *dates))
    urls = ElementTree.fromstring(xml).findall("{*}url")

    assert [u.findtext("{*}loc") for u in urls] == [SITE + "/" + p for p in (*site.PAGES, *dates)]
    assert list(dates) == [f"research/{slug}/" for slug in SLUGS]
    assert not (tmp_path / "research/index.html").exists()
    for path, day in dates.items():
        html = (tmp_path / path / "index.html").read_text()
        assert day == RELEASE["release_run_date"]
        assert f'<link rel="canonical" href="{SITE}/{path}">' in html
        assert "noindex" not in html
        # The theme button's script, and the dose slider's on its own page, each allowed by its hash.
        (csp,) = re.findall(r'"Content-Security-Policy" content="([^"]*)"', html)
        assert csp.count("'sha256-") == html.count("<script>") == (2 if "espresso" in path else 1)
        assert "Private draft" not in html
        assert 'href="../../catalog/' in html
        doc = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)[1])
        assert doc["@type"] == "Article"
        assert doc["url"] == SITE + "/" + path and doc["dateModified"] == day
        for slug in SLUGS:
            assert (f'href="../{slug}/"' in html) == (slug not in path)


@pytest.mark.parametrize(
    "changes",
    [
        {"in_stock": False},
        {"listed": False},  # archived, wholesale or no longer listed: the site's LISTED
        {"price_per_100g": None},
        {"price_per_100g": 0},
        {"price_per_100g": float("nan")},
    ],
)
def test_ineligible_rows_do_not_move_the_median(tmp_path, changes):
    base = rows()
    before = research.reports(base)
    extra = [r | {"price_per_100g": 999} | changes for r in base[:31]]

    assert research.reports(base + extra) == before


def test_a_single_country_blend_counts_in_the_index_and_not_in_the_origin_comparison(tmp_path):
    base = rows()
    blends = [
        r | {"single_origin": False, "price_per_100g": 1} for r in base if r["origin_iso"] == "Ethiopia"
    ] * 3

    before, after = research.reports(base), research.reports(base + blends)

    assert after["ethiopia-vs-kenya"] == before["ethiopia-vs-kenya"]
    assert after["coffee-price-index"]["figure"] == "$1.00" != before["coffee-price-index"]["figure"]


def test_thin_samples_and_missing_release_do_not_leave_stale_pages(tmp_path):
    render(tmp_path, rows())

    dates = render(tmp_path, rows()[:30])

    assert len(dates) == 2
    assert not (tmp_path / "research/ethiopia-vs-kenya").exists()
    for path in dates:
        assert "ethiopia-vs-kenya" not in (tmp_path / path / "index.html").read_text()
    assert not render(tmp_path, rows(), {})
    assert not (tmp_path / "research").exists()
    assert not render(tmp_path, [r | {"roaster_id": "one"} for r in rows()])


def test_the_home_page_and_catalog_link_what_this_release_has(tmp_path):
    """The hubs and the reports, only the ones the build wrote; the nav links them only when present in the build."""
    enough = [r for c in ("Ethiopia", "Kenya") for r in sitedb.coffees(30, 10, origin_country=c)]
    paths = ["origins/", "roasters/", *(f"research/{slug}/" for slug in SLUGS)]

    for rows, linked in ((enough, paths), (enough[:30], paths[:-1]), (enough[:4], [])):
        out = site.build(sitedb.write(tmp_path / "coffee.duckdb", rows), tmp_path / "site").parent
        for page, root in (("", ""), ("catalog/", "../")):
            html = (out / page / "index.html").read_text()
            found = re.findall(rf'<li><a href="{root}((?:origins|roasters|research)/[^"]*)"', html)
            assert found == linked, page
            nav = html.split("<nav")[1].split("</nav>")[0]
            assert (f'href="{root}origins/"' in nav) == ("origins/" in linked)
            assert (f'href="{root}roasters/"' in nav) == ("roasters/" in linked)
            assert (f'href="{root}research/coffee-price-index/"' in nav) == (
                "research/coffee-price-index/" in linked
            )
    for template in ("_common.js", "bot.html", "privacy.html", "terms.html"):
        source = site.environment().loader.get_source(site.environment(), template)[0]
        assert not re.search("research/|origins/|roasters/", source), template


def test_every_figure_says_which_bag_it_comes_from(tmp_path):
    """Beside the headline figure and beside the chart (and the dose slider in it): the cheapest bag, not a regular one
    (#387). The summary says it too, because it stands alone in search results and the structured data."""
    render(tmp_path, rows())

    for slug in SLUGS:
        html = html_of(tmp_path, slug)
        result, chart = html.split('<div class="result">')[1].split("<figure>")
        assert research.BASIS in result and research.BASIS in chart.split("</figure>")[0]
        (description,) = re.findall(r'<meta name="description" content="(.*?)">', html)
        assert "cheapest bag by weight" in description
        assert "coffee cost?" not in html


def test_half_cent_rounds_up_only_after_multiplication(tmp_path):
    render(tmp_path, [r | {"price_per_100g": 4.25} for r in rows()])

    html = html_of(tmp_path, "cost-per-espresso")
    assert "$0.77" in html and "$22.95" in html
    assert 'data-mills="4250"' in html


def test_the_gap_is_the_difference_of_the_two_prices_shown():
    """Medians of $4.005 and $4.010 both read $4.01, so the gap beside them is $0.00, not $0.01."""
    split = {"Ethiopia": (4.00, 4.01), "Kenya": (4.01, 4.01)}
    catalog = [r | {"price_per_100g": split[r["origin_iso"]][i % 30 >= 15]} for i, r in enumerate(rows())]

    report = research.reports(catalog)["ethiopia-vs-kenya"]

    assert report["summary"].count("$4.01") == 2
    assert report["figure"] == "$0.00"


def test_cents_rounds_a_float_median_as_the_exact_one():
    assert research.money((8.02 + 8.03) / 2) == research.money(
        median([research.cents(8.02), research.cents(8.03)])
    )
    assert research.money(8.024999999999999) == "$8.03" and research.money(1234.5) == "$1,234.50"


def test_the_build_counts_preorders_and_leaves_blends_out_of_origins(tmp_path):
    """Through site.build and its SQL: the reports, the home page's chart and the sitemap from one release. A preorder
    counts like any coffee in stock; a blend that names one country isn't that origin; and archived, wholesale and
    delisted coffees count nowhere. None of the flags reaches catalog.json."""
    ethiopia, kenya = {"origin_country": "Ethiopia"}, {"origin_country": "Kenya"}
    odd = {"origin_country": "Ethiopia", "price_per_100g": 99.0}
    db = sitedb.write(
        tmp_path / "coffee.duckdb",
        [
            *sitedb.coffees(20, 10, **ethiopia, price_per_100g=4.0),
            *sitedb.coffees(11, 10, **ethiopia, price_per_100g=6.0, catalog_status="preorder"),
            *sitedb.coffees(31, 10, **kenya, price_per_100g=7.0),
            *sitedb.coffees(40, 10, **odd | {"price_per_100g": 1.0}, is_blend=True),
            *sitedb.coffees(40, 10, **odd, is_wholesale=True),
            *sitedb.coffees(40, 10, **odd, is_listed=False),
            *sitedb.coffees(40, 10, **odd, catalog_status="archived", in_stock=False),
        ],
    )
    out = site.build(db, tmp_path / "site").parent

    versus, index = html_of(out, "ethiopia-vs-kenya"), html_of(out, "coffee-price-index")
    assert "Ethiopia: 31 coffees from 10 roasters" in versus  # with 20 the report wouldn't exist
    assert "$4.00" in versus and "$7.00" in versus and "$3.00" in versus
    assert "102 coffees from 10 roasters" in index  # the blends too: 20 + 11 + 31 + 40
    catalog = (out / "catalog" / "index.html").read_text()
    assert "Ethiopia: $4.00 per 100 g (median of 31 coffees)" in catalog
    assert "Kenya: $7.00 per 100 g (median of 31 coffees)" in catalog
    columns = json.loads((out / "catalog" / "catalog.json").read_text())["columns"]
    assert columns[-2:] == ["roaster_id", "roaster_city"] and not set(site.PAGE_COLUMNS) & set(columns)
    locs = re.findall(r"<loc>(.*?)</loc><lastmod>(.*?)</lastmod>", (out / "sitemap.xml").read_text())
    for slug in SLUGS:
        assert (f"{SITE}/research/{slug}/", sitedb.RELEASE["release_run_date"]) in locs
