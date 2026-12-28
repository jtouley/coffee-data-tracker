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

    def __init__(
        self, products, *, slugs=None, answers=None, robots="", total=None, listed=None, base="product"
    ):
        self.products = {
            p["slug"]: p | {"permalink": f"https://{HOST}/{base}/{p['slug']}/"} for p in products
        }
        self.listed = [p for p in self.products.values() if listed is None or p["id"] in listed]
        self.base = base
        self.slugs = list(self.products) if slugs is None else slugs
        self.answers, self.robots = answers or {}, robots
        self.total = len(self.listed) if total is None else total
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.asked.append(request.url.raw_path.decode())
        if path == "/robots.txt":
            return httpx.Response(200, text=self.robots or "User-agent: *\nDisallow: /wp-admin/\n")
        if path.rstrip("/") in self.answers:
            return self.answers[path.rstrip("/")]
        if path == "/sitemap.xml":
            locs = [f"<url><loc>https://{HOST}/{self.base}/{s}/</loc></url>" for s in self.slugs]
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
            headers = {"X-WP-Total": str(self.total), "X-WP-TotalPages": pages} if self.total else {}
            return httpx.Response(200, json=self.listed[:10], headers=headers)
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
    assert len(by_slug) == 35  # the 34 not listed, and one listed to see that the route answers


def test_a_product_read_by_slug_is_the_one_the_listing_gives():
    """Same id, text, tags, price and hash: nothing downstream sees which way it was read."""
    products = [_product(i) for i in range(1, 13)]
    r = Roaster(roaster_id=HOST, name="S", host=HOST, platform="woocommerce")
    shop = Shop(products)
    assert _fetch(shop)[-1] == woocommerce.parse_product(shop.products["c12"], r)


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
@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_a_refusal_stops_the_read(path, status):
    """Nothing is asked for after it. A pause defers the store; a plain refusal of these addresses leaves the products
    already read as a partial catalog, as the listing alone was before."""
    shop = Shop([_product(i) for i in range(1, 21)], answers={path: httpx.Response(status)})
    with pytest.raises((http.FetchError, PartialCatalog)) as e:
        _fetch(shop)
    assert isinstance(e.value, PartialCatalog) == (status in (401, 403))
    assert shop.asked[-1].rstrip("/").split("?")[0] == path
    if status in (401, 403):
        assert _ids(e.value.items) == list(range(1, 11 if "sitemap" in path else 12))


def test_robots_that_disallow_the_product_addresses_are_kept_to():
    shop = Shop([_product(i) for i in range(1, 21)], robots=f"User-agent: *\nDisallow: {ROUTE}/c\n")
    with pytest.raises(PartialCatalog, match="Blocked") as e:
        _fetch(shop)
    assert len(e.value.items) == 10 and not [a for a in shop.asked if a.startswith(ROUTE + "/c")]


def test_a_store_without_the_route_is_asked_once():
    products = [_product(i) for i in range(1, 45)]
    shop = Shop(products, answers={f"{ROUTE}/c{i}": httpx.Response(404) for i in range(1, 45)})
    with pytest.raises(PartialCatalog, match="10 of 10"):
        _fetch(shop)
    assert (
        len([a for a in shop.asked if a.startswith(ROUTE + "/c")]) == 1 and "/sitemap.xml" not in shop.asked
    )


def test_addresses_with_a_category_are_read():
    products = [_product(i) for i in range(1, 21)]
    shop = Shop(products, base="product/single-origin")
    shop.slugs += ["../../../blog/brewing-guide"]  # /blog/...: not under /product/
    assert _ids(_fetch(shop)) == list(range(1, 21))


def test_pages_that_are_no_product_dont_end_the_read_early():
    products = [_product(i) for i in range(1, 21)]
    shop = Shop(products, slugs=[*(f"guide-{i}" for i in range(30)), *(p["slug"] for p in products)])
    assert len(_fetch(shop)) == 20


def test_a_store_that_stops_answering_is_left_alone():
    products = [_product(i) for i in range(1, 101)]
    shop = Shop(products, answers={f"{ROUTE}/c{i}": httpx.Response(500) for i in range(21, 101)})
    with pytest.raises(PartialCatalog, match="c21") as e:
        _fetch(shop)
    assert _ids(e.value.items) == list(range(1, 21))
    asked = {a.rstrip("/").rsplit("/", 1)[-1] for a in shop.asked}
    assert "c23" in asked and "c24" not in asked  # 3 failures in a row, and no more


def test_a_catalog_with_no_count_is_never_stored_as_whole():
    products = [_product(i) for i in range(1, 21)]
    with pytest.raises(PartialCatalog, match="no X-WP-Total") as e:
        _fetch(Shop(products, total=0))
    assert len(e.value.items) == 20
    with pytest.raises(PartialCatalog):
        _fetch(Shop(products, total=0, answers={"/sitemap.xml": httpx.Response(404)}))
    assert len(_fetch(Shop(products[:9], total=0))) == 9  # under a default page: that was all


def test_sold_out_products_a_store_hides_from_its_listing_are_left_out():
    """The listing and its count leave them out; each still answers by slug. The catalog is whole without them."""
    products = [_product(i, is_in_stock=i % 4 != 0) for i in range(1, 41)]
    shown = {i for i in range(1, 41) if i % 4}
    assert set(_ids(_fetch(Shop(products, listed=shown)))) == shown


def test_a_sold_out_product_never_stands_in_for_one_the_sitemap_leaves_out():
    """20 counted; the sitemap leaves out c20 and lists the hidden, sold-out c21. The numbers match and the set may
    not: partial, so c20 is never delisted."""
    products = [_product(i, is_in_stock=i != 21) for i in range(1, 22)]
    slugs = [f"c{i}" for i in range(1, 22) if i != 20]
    with pytest.raises(PartialCatalog, match="sold-out"):
        _fetch(Shop(products, listed=set(range(1, 21)), slugs=slugs))


def test_an_in_stock_hidden_product_never_stands_in_for_one_in_an_unread_sitemap():
    """20 counted; one of the sitemap's two files can't be read, the other lists 9 of them and a hidden product."""
    products = [_product(i) for i in range(1, 22)]
    index = "".join(f"<sitemap><loc>https://{HOST}/product-{n}.xml</loc></sitemap>" for n in "ab")
    urls = "".join(f"<url><loc>https://{HOST}/product/c{i}/</loc></url>" for i in range(1, 22) if i != 20)
    answers = {
        "/sitemap.xml": httpx.Response(200, text=f"<sitemapindex>{index}</sitemapindex>"),
        "/product-a.xml": httpx.Response(200, text=f"<urlset>{urls}</urlset>"),
        "/product-b.xml": httpx.Response(500),
    }
    with pytest.raises(PartialCatalog, match="product-b.xml"):
        _fetch(Shop(products, listed=set(range(1, 21)), answers=answers))


def test_a_sold_out_product_of_a_store_that_lists_them_is_never_left_out():
    products = [_product(i, is_in_stock=i not in (3, 15)) for i in range(1, 22)]  # c21: in stock, and hidden
    with pytest.raises(PartialCatalog, match="21 products read, X-WP-Total says 20") as e:
        _fetch(Shop(products, listed=set(range(1, 21))))
    assert 15 in _ids(e.value.items)


def test_a_listed_product_whose_slug_is_a_number_doesnt_hide_the_route():
    products = [_product(1, slug="1983"), *(_product(i) for i in range(2, 21))]
    answers = {f"{ROUTE}/1983": httpx.Response(404)}
    assert len(_fetch(Shop(products, answers=answers))) == 20


def _sized(i: int, answers: dict) -> dict:
    answers[f"{ROUTE}/{i}1"] = httpx.Response(200, json={"id": i * 10 + 1, "prices": {"price": "1900"}})
    return _product(i, variations=[{"id": i * 10 + 1}], prices={
        "price": "1800", "price_range": {"min_amount": "1800", "max_amount": "6000"}})  # fmt: skip


def test_a_store_that_refuses_midway_is_asked_for_no_prices_and_keeps_what_was_priced():
    answers: dict = {f"{ROUTE}/c15": httpx.Response(403)}
    products = [_sized(i, answers) if i % 2 else _product(i) for i in range(1, 21)]
    shop = Shop(products, answers=answers)
    with pytest.raises(PartialCatalog, match="403") as e:
        _fetch(shop)
    assert _ids(e.value.items) == [*range(1, 11), 12, 14]
    assert shop.asked[-1].startswith(f"{ROUTE}/c15")


def test_the_deadline_during_the_read_by_slug_keeps_the_listings_priced_products(monkeypatch):
    answers: dict = {}
    products = [_sized(i, answers) if i % 2 else _product(i) for i in range(1, 21)]
    real = woocommerce._slug_product

    def slug_product(client, base, slug):
        if slug == "c15":
            raise http.DeadlineReached("the run's deadline passed")
        return real(client, base, slug)

    monkeypatch.setattr(woocommerce, "_slug_product", slug_product)
    with pytest.raises(PartialCatalog, match="deadline") as e:
        _fetch(Shop(products, answers=answers))
    assert _ids(e.value.items) == [*range(1, 11), 12, 14]


def test_a_sitemap_slug_is_one_part_of_a_path():
    products = [_product(i) for i in range(1, 13)]
    bad = ["..%2F..%2Fwp-admin%2Fadmin-ajax.php", "..%5Cwp-admin"]
    shop = Shop(products, slugs=[*bad, *(p["slug"] for p in products)])
    assert len(_fetch(shop)) == 12
    assert not [a for a in shop.asked if "wp-admin" in a]


def test_a_hidden_product_never_stands_in_for_one_not_read():
    """The sitemap lists 1 hidden product and leaves out none: the count is passed, so it isn't stored as whole."""
    products = [_product(i, is_in_stock=True) for i in range(1, 22)]
    with pytest.raises(PartialCatalog, match="21 products read, X-WP-Total says 20"):
        _fetch(Shop(products, listed=set(range(1, 21)), slugs=["c21", *(f"c{i}" for i in range(1, 21))]))


def test_a_small_catalog_the_first_page_holds_needs_nothing_more():
    shop = Shop([_product(i) for i in range(1, 9)])
    assert len(_fetch(shop)) == 8 and "/sitemap.xml" not in shop.asked
