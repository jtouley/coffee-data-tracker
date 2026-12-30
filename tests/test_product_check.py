"""The roast check's one-page product reader (eval/roast_check/product_check.py), on made-up shops."""

from __future__ import annotations

import json

import httpx
import pytest

from coffeedata import screen
from coffeedata.http import USER_AGENT
from eval.roast_check import product_check

BAG = {"id": 1, "handle": "h", "title": "House Blend", "vendor": "Made Up Coffee", "product_type": "Coffee",
       "tags": [], "body_html": "x" * 5000, "variants": [{"id": 2, "title": "12 oz", "price": "18.00", "grams": 340}]}  # fmt: skip
PLACE = {"id": "p1", "domain": "a.com", "host": "a.com", "platform": "shopify"}


def client(answer, asked, robots="User-agent: *\nAllow: /\n"):
    def serve(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=robots)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return screen.client(transport=httpx.MockTransport(serve), min_interval=0, retries=1)


def test_one_page_of_products_and_nothing_else():
    asked: list = []
    with client(httpx.Response(200, json={"products": [BAG]}), asked) as c:
        rec = product_check.read(c, PLACE)
    assert [r.url.path for r in asked] == ["/robots.txt", "/products.json"]
    assert {r.headers["user-agent"] for r in asked} == {USER_AGENT}
    assert rec["outcome"] == "read" and rec["on_page"] == 1 and rec["requests"] == 2
    [p] = rec["products"]
    assert p["vendor"] == "Made Up Coffee" and len(p["body_text"]) <= product_check.BODY_CHARS


@pytest.mark.parametrize(
    ("answer", "robots", "want"),
    [
        (httpx.Response(200, json={"products": []}), "User-agent: *\nDisallow: /\n", "refused"),
        (httpx.Response(404), "", "http_404"),
        (httpx.Response(429), "", "http_429"),
        (httpx.Response(200, text="<html>"), "", "http_200"),
        (httpx.ReadTimeout("slow"), "", "timeout"),
        (httpx.ConnectError("down"), "", "unreachable"),
    ],
)
def test_a_shop_that_gives_no_list_is_recorded_and_asked_once(answer, robots, want):
    asked: list = []
    with client(answer, asked, robots) as c:
        rec = product_check.read(c, PLACE)
    assert rec["outcome"] == want and rec["products"] == []
    assert sum(r.url.path != "/robots.txt" for r in asked) == (0 if want == "refused" else 1)


def test_every_shop_gets_a_line(tmp_path, monkeypatch):
    make = client(httpx.Response(200, json={"products": [BAG]}), [])
    monkeypatch.setattr(product_check.screen, "client", lambda **_: make)
    (tmp_path / "in").write_text("".join(json.dumps(PLACE | {"id": i}) + "\n" for i in "ab"))
    product_check.main([str(tmp_path / "in"), str(tmp_path / "out")], pause=0)
    assert [json.loads(x)["id"] for x in (tmp_path / "out").read_text().splitlines()] == ["a", "b"]
