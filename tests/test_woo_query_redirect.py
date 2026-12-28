"""WooCommerce stores that redirect every query string away: `?per_page=100&page=2` lands on the bare address, which
answers the first 10 products each time. The rest of the catalog is read product by product, from the sitemap's slugs
at `products/<slug>`. Synthetic store only (`*.example`)."""

from __future__ import annotations

import httpx
import pytest

from coffeedata import http
from coffeedata.adapters import woocommerce
from coffeedata.http import PartialCatalog, PoliteClient
from coffeedata.models import Roaster

HOST = "stripper.example"
ROUTE = "/wp-json/wc/store/v1/products"


def _product(i: int, **kw) -> dict:
    return {"id": i, "name": f"Coffee {i}", "slug": f"c{i}", "parent": 0, "prices": {"price": "1800"},
            "short_description": f"<p>Notes {i}</p>", "tags": [{"name": "single"}]} | kw  # fmt: skip


class Shop:
    """A store whose web server drops any query and adds a trailing slash, each with its own redirect. `answers`: path
    -> response, before anything else."""

    def __init__(self, products: list[dict], *, slugs=None, answers=None, robots="", total=None):
        self.products = {p["slug"]: p for p in products}
        self.slugs = list(self.products) if slugs is None else slugs
        self.answers, self.robots = answers or {}, robots
        self.total = len(products) if total is None else total
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.asked.append(request.url.raw_path.decode())
        if path == "/robots.txt":
            return httpx.Response(200, text=self.robots or "User-agent: *\nDisallow: /wp-admin/\n")
        if path.rstrip("/") in self.answers:
            return self.answers[path.rstrip("/")]
        if path == "/sitemap.xml":
            locs = [f"<url><loc>https://{HOST}/product/{s}/</loc></url>" for s in self.slugs]
            return httpx.Response(200, text=f"<urlset>{''.join(locs)}</urlset>")
        if request.url.query:
            to = path if path.endswith("/") else path + "/"
            return httpx.Response(
                301, headers={"location": f"https://{HOST}{to if path != to else path[:-1]}"}
            )
        if not path.endswith("/"):
            return httpx.Response(301, headers={"location": f"https://{HOST}{path}/"})
        if path == ROUTE + "/":
            pages = str(-(-self.total // 10))
            return httpx.Response(200, json=list(self.products.values())[:10],
                                  headers={"X-WP-Total": str(self.total), "X-WP-TotalPages": pages})  # fmt: skip
        p = self.products.get(path.rstrip("/").rsplit("/", 1)[-1])
        return httpx.Response(200, json=p) if p else httpx.Response(404, json={"code": "invalid_slug"})


def _fetch(shop: Shop):
    with PoliteClient(min_interval=0, retries=1, transport=httpx.MockTransport(shop)) as c:
        return woocommerce.fetch(c, Roaster(roaster_id=HOST, name="S", host=HOST, platform="woocommerce"))


def _ids(items) -> list[int]:
    return sorted(int(i.product_id) for i in items)


def test_the_catalog_is_read_whole_product_by_product():
    products = [_product(i) for i in range(1, 45)]
    shop = Shop(products)
    items = _fetch(shop)
    assert _ids(items) == list(range(1, 45))
    # the listing once (3 redirects, then its 10 products), and never a second page of it
    assert len([a for a in shop.asked if a.split("?")[0].rstrip("/") == ROUTE]) == 4
    by_slug = [a for a in shop.asked if a.startswith(ROUTE + "/c") and a.endswith("/")]
    assert len(by_slug) == 34  # the 10 already listed aren't asked for again


def test_a_product_read_by_slug_is_the_one_the_listing_gives():
    """Same id, text, tags, price and hash: nothing downstream sees which way it was read."""
    products = [_product(i) for i in range(1, 13)]
    r = Roaster(roaster_id=HOST, name="S", host=HOST, platform="woocommerce")
    assert _fetch(Shop(products))[-1] == woocommerce.parse_product(products[-1], r)


def test_sizes_with_their_own_prices_are_priced():
    sized = _product(11, variations=[{"id": 111}, {"id": 112}], prices={
        "price": "1800", "price_range": {"min_amount": "1800", "max_amount": "6000"}})  # fmt: skip
    sizes = {f"{ROUTE}/{v}": httpx.Response(200, json={"id": v, "prices": {"price": p}})
             for v, p in ((111, "1800"), (112, "6000"))}  # fmt: skip
    items = _fetch(Shop([_product(i) for i in range(1, 11)] + [sized], answers=sizes))
    assert [v.price_usd for v in items[-1].variants] == [18.0, 60.0]


def test_a_sitemap_page_that_is_no_product_is_passed_over():
    products = [_product(i) for i in range(1, 13)]
    shop = Shop(products, slugs=["gone", "..", "%2e%2e", *(p["slug"] for p in products)])
    assert len(_fetch(shop)) == 12
    assert not [a for a in shop.asked if ".." in a or "%2e" in a.lower()]


def test_a_slug_that_reads_as_another_products_id_is_not_that_product():
    products = [_product(i) for i in range(1, 12)]
    answers = {f"{ROUTE}/2023": httpx.Response(200, json=_product(2023, slug="old-mug"))}
    items = _fetch(Shop(products, slugs=["2023", *(p["slug"] for p in products)], answers=answers))
    assert _ids(items) == list(range(1, 12))


def test_products_the_sitemap_leaves_out_make_it_partial():
    products = [_product(i) for i in range(1, 21)]
    with pytest.raises(PartialCatalog, match="15 products read, X-WP-Total says 20") as e:
        _fetch(Shop(products, slugs=[f"c{i}" for i in range(1, 16)]))
    assert _ids(e.value.items) == list(range(1, 16))


@pytest.mark.parametrize("path", ["/sitemap.xml", f"{ROUTE}/c15"])
def test_a_failure_keeps_what_was_read_as_partial(path):
    products = [_product(i) for i in range(1, 21)]
    with pytest.raises(PartialCatalog, match="read") as e:
        _fetch(Shop(products, answers={path: httpx.Response(500)}))
    assert _ids(e.value.items) == (
        list(range(1, 11)) if "sitemap" in path else [i for i in range(1, 21) if i != 15]
    )


@pytest.mark.parametrize("path", ["/sitemap.xml", f"{ROUTE}/c12"])
@pytest.mark.parametrize("status", [403, 429, 503])
def test_a_refusal_stops_the_read(path, status):
    shop = Shop([_product(i) for i in range(1, 21)], answers={path: httpx.Response(status)})
    with pytest.raises(http.FetchError) as e:
        _fetch(shop)
    assert not isinstance(e.value, PartialCatalog) and shop.asked[-1].rstrip("/").split("?")[0] == path


def test_robots_that_disallow_the_product_addresses_are_kept_to():
    shop = Shop([_product(i) for i in range(1, 21)], robots=f"User-agent: *\nDisallow: {ROUTE}/c\n")
    with pytest.raises(http.Blocked):
        _fetch(shop)
    assert not [a for a in shop.asked if a.startswith(ROUTE + "/c")]


def test_a_store_without_the_route_is_asked_ten_times_at_most():
    products = [_product(i) for i in range(1, 45)]
    shop = Shop(products, answers={f"{ROUTE}/c{i}": httpx.Response(404) for i in range(1, 45)})
    with pytest.raises(PartialCatalog, match="10 products read, X-WP-Total says 44"):
        _fetch(shop)
    assert len([a for a in shop.asked if a.startswith(ROUTE + "/c")]) == woocommerce.MAX_SLUG_MISSES


def test_a_small_catalog_the_first_page_holds_needs_nothing_more():
    shop = Shop([_product(i) for i in range(1, 9)])
    assert len(_fetch(shop)) == 8 and "/sitemap.xml" not in shop.asked
