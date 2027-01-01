"""A miss must never be stored as a successful (empty or partial) catalog: PR #9 review MF-1 / MF-2."""

import httpx
import pytest
import respx

from coffeedata import ingest
from coffeedata.adapters import generic, squarespace
from coffeedata.http import FetchError, PartialCatalog, PoliteClient
from coffeedata.models import Roaster

SQ = Roaster(roaster_id="sq.com", name="SQ", host="sq.com", platform="squarespace?")
GEN = Roaster(roaster_id="gen.com", name="GEN", host="gen.com", platform="other")
PATHS = squarespace.COMMON_SHOP_PATHS
ITEM = {
    "id": "i1",
    "title": "Ethiopia Guji",
    "fullUrl": "/shop/p/guji",
    "productType": 1,
    "variants": [
        {"id": "v1", "attributes": {"size": "12oz"}, "priceMoney": {"value": "20.00"}, "unlimited": True}
    ],
}


def collection(items):
    return httpx.Response(200, json={"items": items, "pagination": None})


@pytest.fixture
def catalog_routes():
    with respx.mock(assert_all_called=False) as m:
        m.get("https://sq.com/robots.txt").mock(return_value=httpx.Response(404))
        m.get("https://gen.com/robots.txt").mock(return_value=httpx.Response(404))
        m.get("https://sq.com/sitemap.xml").mock(return_value=httpx.Response(404))
        yield m


def sq_paths(mock, responses: dict[str, httpx.Response], default: httpx.Response):
    for p in PATHS:
        mock.get(f"https://sq.com{p}").mock(return_value=responses.get(p, default))


def fetch_sq():
    with PoliteClient(min_interval=0, retries=1) as c:
        return squarespace.fetch(c, SQ)


def test_S1_every_path_403_raises(catalog_routes):
    sq_paths(catalog_routes, {}, httpx.Response(403))
    with pytest.raises(FetchError):
        fetch_sq()


def test_S2_404_then_json_collection(catalog_routes):
    sq_paths(catalog_routes, {"/store": collection([ITEM])}, httpx.Response(404))
    assert [i.title for i in fetch_sq()] == ["Ethiopia Guji"]


def test_S3_empty_collections_are_an_empty_catalog(catalog_routes):
    sq_paths(catalog_routes, {}, collection([]))
    assert fetch_sq() == []


def test_S4_later_page_failure_raises(catalog_routes):
    first = httpx.Response(
        200, json={"items": [ITEM], "pagination": {"nextPage": True, "nextPageOffset": 99}}
    )
    route = catalog_routes.get("https://sq.com/shop")
    route.side_effect = [first, httpx.Response(403)]
    with pytest.raises(FetchError):
        fetch_sq()


def test_S5_html_then_json_collection(catalog_routes):
    sq_paths(
        catalog_routes,
        {"/shop": httpx.Response(200, text="<html>shop</html>"), "/store": collection([ITEM])},
        httpx.Response(404),
    )
    assert len(fetch_sq()) == 1


def test_S6_every_path_404_is_no_shop(catalog_routes):
    sq_paths(catalog_routes, {}, httpx.Response(404))
    assert fetch_sq() == []


def test_squarespace_400_raises(catalog_routes):  # S7
    sq_paths(catalog_routes, {}, httpx.Response(400))
    with pytest.raises(FetchError):
        fetch_sq()


def test_S8_challenge_html_everywhere_raises(catalog_routes):
    sq_paths(catalog_routes, {}, httpx.Response(200, text="<html>Checking your browser… challenge</html>"))
    with pytest.raises(FetchError):
        fetch_sq()


def test_squarespace_robots_disallow_raises():
    with respx.mock(assert_all_called=False) as m:
        m.get("https://sq.com/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        )
        route = m.get(url__regex=r"https://sq.com/.+").mock(return_value=collection([ITEM]))
        with pytest.raises(FetchError):
            fetch_sq()
        assert route.call_count == 0


# --- generic -------------------------------------------------------------------------------------


def sitemap(n):
    return httpx.Response(
        200,
        text="<urlset>"
        + "".join(f"<url><loc>https://gen.com/products/p{i}</loc></url>" for i in range(n))
        + "</urlset>",
    )


def page(name):
    return httpx.Response(
        200,
        text=f'<script type="application/ld+json">{{"@type": "Product", "name": "{name} 12oz", '
        f'"sku": "{name}", "offers": {{"price": "20"}}}}</script>',
    )


def fetch_gen():
    with PoliteClient(min_interval=0, retries=1) as c:
        return generic.fetch(c, GEN)


def test_generic_one_failed_page_is_partial_not_whole(
    catalog_routes,
):  # G1: never stored as the whole catalog
    catalog_routes.get("https://gen.com/sitemap.xml").mock(return_value=sitemap(3))
    catalog_routes.get("https://gen.com/products/p0").mock(return_value=page("A"))
    catalog_routes.get("https://gen.com/products/p1").mock(return_value=httpx.Response(500))
    catalog_routes.get("https://gen.com/products/p2").mock(return_value=page("C"))
    with pytest.raises(PartialCatalog) as e:
        fetch_gen()
    assert sorted(i.title for i in e.value.items) == ["A 12oz", "C 12oz"]
    assert "1 product pages failed: https://gen.com/products/p1 (HTTP 500)" in str(e.value)


def test_G2_all_pages_fail_raises(catalog_routes):
    catalog_routes.get("https://gen.com/sitemap.xml").mock(return_value=sitemap(3))
    catalog_routes.get(url__regex=r"https://gen.com/products/p\d+").mock(return_value=httpx.Response(500))
    with pytest.raises(FetchError):
        fetch_gen()


def test_G3_pages_without_markup_are_an_empty_catalog_after_reading_every_one(catalog_routes):
    """No giving up after the first pages without Product markup (the old GIVE_UP_AFTER = 10): every page is read."""
    assert not hasattr(generic, "GIVE_UP_AFTER")
    catalog_routes.get("https://gen.com/sitemap.xml").mock(return_value=sitemap(12))
    route = catalog_routes.get(url__regex=r"https://gen.com/products/p\d+").mock(
        return_value=httpx.Response(200, text="<p>hi</p>")
    )
    assert fetch_gen() == []
    assert route.call_count == 12


def test_generic_blocked_sitemap_raises():
    with respx.mock(assert_all_called=False) as m:
        m.get("https://gen.com/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        )
        with pytest.raises(FetchError):
            fetch_gen()


def test_generic_sitemap_error_raises(catalog_routes):
    catalog_routes.get("https://gen.com/sitemap.xml").mock(return_value=httpx.Response(503))
    with pytest.raises(FetchError):
        fetch_gen()


def test_generic_without_sitemap_is_empty(catalog_routes):
    catalog_routes.get("https://gen.com/sitemap.xml").mock(return_value=httpx.Response(404))
    assert fetch_gen() == []


def test_squarespace_403_week_is_an_error_not_an_empty_catalog(lake, catalog_routes):
    """End to end, the reviewer's MF-1 reproduction: the fetch row is an error and no snapshot is written."""
    sq_paths(catalog_routes, {}, httpx.Response(403))
    ingest.run(lake, [SQ], "2026-10-26", workers=1)
    con = lake.connect()
    assert con.execute(f"select status from {lake.scan('fetches')}").fetchall() == [("error",)]
    assert con.execute(f"select count(*) from {lake.scan('snapshots')}").fetchone()[0] == 0


def test_generic_404_page_is_a_delisted_product(
    catalog_routes,
):  # G4: a stale sitemap entry isn't a failed fetch
    catalog_routes.get("https://gen.com/sitemap.xml").mock(return_value=sitemap(3))
    catalog_routes.get("https://gen.com/products/p0").mock(return_value=page("A"))
    catalog_routes.get("https://gen.com/products/p1").mock(return_value=httpx.Response(404))
    catalog_routes.get("https://gen.com/products/p2").mock(return_value=page("C"))
    assert sorted(i.title for i in fetch_gen()) == ["A 12oz", "C 12oz"]
