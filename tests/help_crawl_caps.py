"""Shared test helpers, moved unchanged from test_crawl_caps.py so other test modules don't import a test module."""

from __future__ import annotations

import httpx
import pytest

from coffeedata import http
from coffeedata.http import PoliteClient
from coffeedata.models import Roaster

BASE = "https://w.com/wp-json/wc/store/v1/products"


def _r(host: str, platform: str) -> Roaster:
    return Roaster(roaster_id=host, name=host, host=host, platform=platform)


class Clock:
    """http's clock: a handler moves it past the client's deadline mid-catalog."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(http, "time", c)
    return c


class Site:
    """A MockTransport that records every request (robots.txt aside) and answers with `handler`."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        self.requests.append(req)
        return self.handler(req)

    def client(self, **kw) -> PoliteClient:
        return PoliteClient(min_interval=0, retries=1, transport=httpx.MockTransport(self), **kw)


def _woo_store(n_products: int, sizes: int, ignore_type: bool = False, bulk_status: int = 200):
    """A Store API: n_products variable products of `sizes` sizes each, priced 10 + size (minor units x100). It
    answers type=variation&parent=... with those parents' variations (ignore_type: it ignores type and parent, as an
    older Store API might), and /products/<variation id> with that one."""
    products, variations = [], []
    for i in range(n_products):
        pid = 10_000 + i
        vs = [
            {"id": pid * 1000 + s, "attributes": [{"name": "Size", "value": f"{s + 1} lb"}]}
            for s in range(sizes)
        ]
        products.append({"id": pid, "name": f"Coffee {i}", "slug": f"c{i}", "variations": vs,
                         "prices": {"price": "1000", "currency_minor_unit": 2,
                                    "price_range": {"min_amount": "1000", "max_amount": "9000"}}})  # fmt: skip
        variations += [{"id": v["id"], "parent": pid, "prices": {"price": str(1000 + 100 * s),
                        "currency_minor_unit": 2}} for s, v in enumerate(vs)]  # fmt: skip
    by_id = {v["id"]: v for v in variations}

    def handler(req: httpx.Request) -> httpx.Response:
        q = req.url.params
        tail = req.url.path.removeprefix("/wp-json/wc/store/v1/products").strip("/")
        if tail:
            return httpx.Response(200, json=by_id[int(tail)])
        per_page, page = int(q.get("per_page", 10)), int(q.get("page", 1))
        rows = products
        if q.get("type") == "variation" and not ignore_type:
            if bulk_status != 200:
                return httpx.Response(bulk_status, text="<html>sg-captcha</html>")
            parents = {int(x) for x in q["parent"].split(",")}
            rows = [v for v in variations if v["parent"] in parents]
        return httpx.Response(200, json=rows[(page - 1) * per_page : page * per_page])

    return handler, variations


def _urlset(urls) -> str:
    return "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"
