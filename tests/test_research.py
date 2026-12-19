"""The research URLs are public only through direct links, other reports and sitemap.xml."""

import json
import re
from xml.etree import ElementTree

from coffeedata import site

SITE = "https://registry.coffee"
RELEASE = {"release_run_date": "2026-12-14", "release_build_id": "test-release"}
SLUGS = ("coffee-price-index", "cost-per-espresso", "ethiopia-vs-kenya")


def rows():
    return [
        dict(
            coffee_id=f"{country}-{i}",
            roaster_id=str(i % 5),
            origin_country=country,
            catalog_status="available",
            in_stock=True,
            price_per_100g=price,
            title="Private draft",
        )
        for country, price in [("Ethiopia", 4), ("Kenya", 6)]
        for i in range(30)
    ]


def render(out, catalog, release=RELEASE):
    return site.write_research(out, release, catalog, site.links("", SITE))


def test_only_published_pages_enter_sitemap(tmp_path):
    dates = render(tmp_path, rows())

    xml = site.sitemap_xml(SITE, dates | {"draft/": "2026-12-14"})
    urls = ElementTree.fromstring(xml).findall("{*}url")

    assert [u.findtext("{*}loc") for u in urls] == [SITE + "/" + p for p in (*site.PAGES, *dates)]
    assert list(dates) == [f"research/{slug}/" for slug in SLUGS]
    assert not (tmp_path / "research/index.html").exists()
    for path, day in dates.items():
        html = (tmp_path / path / "index.html").read_text()
        assert day == RELEASE["release_run_date"]
        assert f'<link rel="canonical" href="{SITE}/{path}">' in html
        assert "Content-Security-Policy" in html and "noindex" not in html
        assert "Private draft" not in html and "hamburger" not in html
        assert 'href="../../catalog/' in html
        doc = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)[1])
        assert doc["url"] == SITE + "/" + path and doc["dateModified"] == day
        for slug in SLUGS:
            assert (f'href="../{slug}/"' in html) == (slug not in path)


def test_ineligible_rows_do_not_move_the_median(tmp_path):
    catalog = rows()
    for changes in (
        {"in_stock": False},
        {"catalog_status": "archived"},
        {"catalog_status": "preorder"},
        {"price_per_100g": None},
        {"price_per_100g": 0},
        {"price_per_100g": float("nan")},
    ):
        catalog.append(catalog[0] | {"coffee_id": str(len(catalog)), "price_per_100g": 999} | changes)

    render(tmp_path, catalog)

    index, dose, origins = [(tmp_path / "research" / slug / "index.html").read_text() for slug in SLUGS]
    assert "$5.00" in index and "60 listings" in index
    assert "$0.90" in dose and "18 g" in dose
    assert "$4.00" in origins and "$6.00" in origins and "$2.00" in origins


def test_thin_samples_and_missing_release_do_not_leave_stale_links(tmp_path):
    render(tmp_path, rows())

    dates = render(tmp_path, rows()[:30])

    assert len(dates) == 2
    assert not (tmp_path / "research/ethiopia-vs-kenya/index.html").exists()
    for path in dates:
        assert "ethiopia-vs-kenya" not in (tmp_path / path / "index.html").read_text()
    assert not render(tmp_path, rows(), {})
    assert not list(tmp_path.rglob("index.html"))
    assert not render(tmp_path, [r | {"roaster_id": "one"} for r in rows()])


def test_no_research_navigation_on_existing_surfaces():
    for template in (
        "landing.html",
        "index.html",
        "_nav.html",
        "_common.js",
        "bot.html",
        "privacy.html",
        "terms.html",
    ):
        assert "research/" not in site.environment().loader.get_source(site.environment(), template)[0]


def test_half_cent_rounds_up_only_after_multiplication(tmp_path):
    catalog = [r | {"price_per_100g": 4.25} for r in rows()]

    render(tmp_path, catalog)

    html = (tmp_path / "research/cost-per-espresso/index.html").read_text()
    assert "$0.77" in html and "$22.95" in html
    assert 'data-mills="4250"' in html
