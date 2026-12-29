from datetime import date

import httpx
import pytest
import respx

from coffeedata import ingest
from coffeedata.connectors import CONNECTORS
from coffeedata.http import DeadlineReached, FetchError, PartialCatalog
from coffeedata.models import CatalogItem, Roaster

from .conftest import load
from .lakehelp import probe, product, run


def _roasters():
    return [
        Roaster(roaster_id="onyxcoffeelab.com", name="Onyx", host="onyxcoffeelab.com", platform="shopify"),
        Roaster(roaster_id="broken.com", name="Broken", host="broken.com", platform="shopify"),
    ]


def test_run_records_ok_and_failed_fetches(lake):
    with respx.mock(assert_all_called=False) as m:
        m.get(url__regex=r"https://[^/]+/robots.txt").mock(return_value=httpx.Response(404))
        m.get("https://onyxcoffeelab.com/products.json").mock(
            return_value=httpx.Response(200, json=load("shopify_onyxcoffeelab.json"))
        )
        m.get("https://broken.com/products.json").mock(return_value=httpx.Response(403))
        out = ingest.run(lake, _roasters(), "2026-10-26", workers=2)
    shopify = out["by_adapter"]["shopify"]
    assert (shopify["roasters"], shopify["errors"], shopify["with_products"]) == (2, 1, 1)
    con = lake.connect()
    fetches = dict(con.execute(f"select roaster_id, status from {lake.scan('fetches')}").fetchall())
    assert fetches == {"onyxcoffeelab.com": "ok", "broken.com": "error"}
    # The failed roaster wrote no snapshot rows at all (review finding 1): nothing can look delisted.
    snap = dict(
        con.execute(f"select roaster_id, count(*) from {lake.scan('snapshots')} group by 1").fetchall()
    )
    assert snap == {"onyxcoffeelab.com": 12}
    n_bodies = con.execute(f"select count(*) from {lake.scan('bodies')}").fetchone()[0]
    n_enrich = con.execute(f"select count(*) from {lake.scan('enrichments')}").fetchone()[0]
    # ELT: extract and load only. No enrichment rows, and no crawl-time coffee judgement in the raw rows.
    assert n_bodies > 0 and n_enrich == 0
    assert (
        con.execute(f"select count(*) from {lake.scan('snapshots')} where is_coffee is not null").fetchone()[
            0
        ]
        == 0
    )
    assert (
        con.execute(f"select count(*) from {lake.scan('fetches')} where coffees is not null").fetchone()[0]
        == 0
    )


def test_odd_payload_is_one_roasters_error_not_the_runs(lake, monkeypatch):
    def boom(client, roaster):
        raise TypeError("'str' object has no attribute 'get'")

    monkeypatch.setattr(ingest, "fetch_catalog", boom)
    out = ingest.run(lake, _roasters()[:1], "2026-10-26", workers=1)
    assert out["by_adapter"]["shopify"]["errors"] == 1 and "TypeError" in out["failures"][0]


def test_rerun_skips_done_and_does_not_reenrich(lake, monkeypatch):
    from coffeedata import registry
    from coffeedata.registry import RoasterState

    states = [RoasterState(r, "pending", None) for r in _roasters()]
    monkeypatch.setattr(registry, "current", lambda lake, **k: states)
    with respx.mock(assert_all_called=False) as m:
        m.get(url__regex=r"https://[^/]+/robots.txt").mock(return_value=httpx.Response(404))
        m.get("https://onyxcoffeelab.com/products.json").mock(
            return_value=httpx.Response(200, json=load("shopify_onyxcoffeelab.json"))
        )
        m.get("https://broken.com/products.json").mock(return_value=httpx.Response(403))
        ingest.run(lake, ingest.select(lake, "2026-10-26"), "2026-10-26", workers=2)
        todo = ingest.select(lake, "2026-10-26")
        assert [r.roaster_id for r in todo] == ["broken.com"]  # only the failure is retried
        assert [r.roaster_id for r in ingest.select(lake, "2026-10-26", retry_failed=True)] == ["broken.com"]
        ingest.run(lake, ingest.select(lake, "2026-11-02"), "2026-11-02", workers=2)  # next week: same bodies
    con = lake.connect()
    per_run = dict(
        con.execute(f"select run_date, count(*) from {lake.scan('snapshots')} group by 1").fetchall()
    )
    assert per_run == {date(2026, 10, 26): 12, date(2026, 11, 2): 12}
    dup = con.execute(
        f"select count(*) - count(distinct (roaster_id, product_id, body_hash)) "
        f"from {lake.scan('enrichments')}"
    ).fetchone()[0]
    assert dup == 0


def test_a_bare_429_or_503_fetch_error_is_a_block_and_deferrable():
    """fetch_json and catalog_json raise FetchError("HTTP 429 ...") with no HTTPStatusError cause (WooCommerce,
    Squarespace, Square Online): still a block, retried in the deferred rounds and counted in first contacts."""
    from coffeedata.http import FetchError

    for status in (429, 503):
        e = FetchError(f"HTTP {status} https://x.com/wp-json/wc/store/v1/products", status=status)
        assert ingest.blocked(e) and ingest.deferrable(e)
    e = FetchError("HTTP 500 https://x.com/wp-json/wc/store/v1/products", status=500)
    assert not ingest.blocked(e) and not ingest.deferrable(e)
    assert not ingest.blocked(FetchError("not JSON: https://x.com/shop?format=json"))


def test_a_partial_fetch_is_never_a_stores_known_size(lake):
    """known_products lets a short page end a catalog; a partial read (120 of 991) must not become that size."""
    run(lake, "2026-10-19", "onyxcoffeelab.com", [product(str(i)) for i in range(5)])
    run(lake, "2026-10-26", "onyxcoffeelab.com", [product("0"), product("1")], partial=True)
    assert ingest.known_products(lake) == {"onyxcoffeelab.com": 5}


MOVED = Roaster(roaster_id="moved.com", name="M", host="moved.com", platform="other")


def _moved(lake, adapter="woocommerce", host="shop.moved.com"):
    """A store its connector read, then a probe called generic."""
    probe(lake, "2026-10-26", "moved.com", platform=adapter, final_host=host)
    run(lake, "2026-10-26", "moved.com", [product("1")], adapter=adapter)
    probe(lake, "2026-11-02", "moved.com", platform="other")


def _item(r: Roaster, pid: str) -> CatalogItem:
    return CatalogItem(roaster_id=r.roaster_id, product_id=pid, handle=pid, title="Kenya", url=f"https://{r.host}/{pid}",
                       platform=r.adapter)  # fmt: skip


def _crawl(lake, monkeypatch, answers: dict):
    """Crawl MOVED with fetch_catalog answering per connector; (the fetches row, the (connector, host) asked)."""
    asked = []

    def fetch(client, r, *a, **k):
        asked.append((r.adapter, r.host))
        if isinstance(got := answers[r.adapter], Exception):
            raise got
        return [_item(r, p) for p in got]

    monkeypatch.setattr(ingest, "fetch_catalog", fetch)
    monkeypatch.setattr(ingest, "DEFERRED_ROUNDS", 0)  # no waiting for the retry of a block
    ingest.run(lake, [MOVED], "2026-11-02", workers=1)
    row = lake.connect().execute(
        f"select adapter, status, products, coalesce(partial, false) from {lake.scan('fetches')} "
        "where run_date = '2026-11-02'").fetchall()  # fmt: skip
    return row, asked


def test_a_generic_crawl_that_reads_nothing_asks_the_connector_that_worked(lake, monkeypatch):
    _moved(lake)
    row, asked = _crawl(lake, monkeypatch, {"generic": [], "woocommerce": ["1", "2"]})
    assert asked == [("generic", "moved.com"), ("woocommerce", "shop.moved.com")]
    assert row == [("woocommerce", "ok", 2, False)]


def test_a_generic_crawl_that_reads_the_store_asks_nobody_else(lake, monkeypatch):
    _moved(lake)
    row, asked = _crawl(lake, monkeypatch, {"generic": ["1"]})
    assert asked == [("generic", "moved.com")] and row == [("generic", "ok", 1, False)]


@pytest.mark.parametrize("before", [[], ValueError("not JSON"), FetchError("HTTP 404", status=404)])
def test_the_empty_answer_stands_when_the_old_connector_reads_nothing_either(lake, monkeypatch, before):
    _moved(lake)
    row, _ = _crawl(lake, monkeypatch, {"generic": [], "woocommerce": before})
    assert row == [("generic", "ok", 0, False)]


def _no_answer() -> FetchError:
    e = FetchError("ConnectError https://moved.com/x")
    e.__cause__ = httpx.ConnectError("reset")
    return e


@pytest.mark.parametrize("failure", [FetchError("HTTP 429", status=429), FetchError("HTTP 502", status=502), _no_answer(), DeadlineReached("the run's deadline"),
                                     PartialCatalog("0 of 100 products read", [])])  # fmt: skip
def test_a_passing_failure_of_the_old_connector_is_the_fetchs(lake, monkeypatch, failure):
    _moved(lake)
    row, _ = _crawl(lake, monkeypatch, {"generic": [], "woocommerce": failure})
    assert {r[:3] for r in row} == {("generic", "error", 0)}  # not an empty catalog: asked again this week
    assert "moved.com" not in ingest._done_and_tried(lake, "2026-11-02")[0]


def test_what_the_old_connector_reads_in_part_is_partial(lake, monkeypatch):
    _moved(lake)
    part = PartialCatalog("stopped", [_item(MOVED, "1")])
    row, _ = _crawl(lake, monkeypatch, {"generic": [], "woocommerce": part})
    assert row == [("woocommerce", "ok", 1, True)]


@pytest.mark.parametrize("adapter", ["shopify", "squarespace"])
def test_a_platform_with_a_shared_budget_is_only_asked_by_its_own_job(lake, monkeypatch, adapter):
    _moved(lake, adapter)
    row, asked = _crawl(lake, monkeypatch, {"generic": []})
    assert asked == [("generic", "moved.com")] and row == [("generic", "ok", 0, False)]


def test_the_connector_before_is_never_asked_on_another_stores_host(lake):
    _moved(lake, host="other-store.com")
    assert ingest.connectors_before(lake, [MOVED])["moved.com"].host == "moved.com"


@pytest.mark.parametrize("platform", ["shopify", "wix?", "squarespace?"])
def test_a_store_that_moved_to_another_platform_is_left_there(lake, platform):
    _moved(lake)
    assert ingest.connectors_before(lake, [MOVED.model_copy(update={"platform": platform})]) == {}
    assert "moved.com" in ingest.connectors_before(
        lake, [MOVED.model_copy(update={"platform": "woocommerce?"})]
    )


def test_only_connectors_without_a_platform_budget_are_asked_again():
    assert all(CONNECTORS[c].rps is None for c in ingest.ASKED_AGAIN)


def test_a_blocked_fallback_is_retried_as_the_generic_crawls(lake, monkeypatch):
    """A 429, then a 404 on the retry: the retry starts from the generic crawl again, whose empty answer stands."""
    _moved(lake)
    asked, answers = [], [FetchError("HTTP 429", status=429), FetchError("HTTP 404", status=404)]

    def fetch(client, r, *a, **k):
        asked.append(r.adapter)
        if r.adapter == "generic":
            return []
        raise answers.pop(0)

    monkeypatch.setattr(ingest, "fetch_catalog", fetch)
    monkeypatch.setattr(ingest, "DEFERRED_ROUNDS", 1)
    monkeypatch.setattr(ingest, "DEFERRED_BACKOFFS", (0.0,))
    monkeypatch.setattr(ingest, "DEFERRED_SPREAD", 0.0)
    ingest.run(lake, [MOVED], "2026-11-02", workers=1)
    assert asked == ["generic", "woocommerce"] * 2
    rows = lake.connect().execute(f"select adapter, status, products from {lake.scan('fetches')} "
                                  "where run_date = '2026-11-02'").fetchall()  # fmt: skip
    assert ("generic", "ok", 0) in rows and {a for a, *_ in rows} == {"generic"}
