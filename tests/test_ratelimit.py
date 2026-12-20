"""Shopify limits by client IP across all its stores (run 2026-10-28: 920 Shopify fetches failed on 429s), so
every Shopify store shares one request budget, and a 429 from any of them pauses them all."""

import threading
import time
from datetime import UTC, datetime

import httpx
import pytest
import respx

from coffeedata import discover, http, ingest
from coffeedata.adapters import fetch_catalog
from coffeedata.connectors import end_status
from coffeedata.http import FetchError, PoliteClient
from coffeedata.models import Roaster
from coffeedata.ratelimit import PlatformLimiter, RateLimited, retry_after_seconds


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, d: float) -> None:
        self.sleeps.append(round(d, 6))
        self.t += d


def limiter(clock: FakeClock, rate=4.0, **kw) -> PlatformLimiter:
    return PlatformLimiter("shopify", rate=rate, max_concurrent=8, clock=clock, sleep=clock.sleep, **kw)


def resp(status: int, retry_after: str | None = None) -> httpx.Response:
    return httpx.Response(status, headers={"retry-after": retry_after} if retry_after is not None else {})


def _r(host: str, platform: str = "shopify") -> Roaster:
    return Roaster(roaster_id=host, name="R", host=host, platform=platform)


def _page(ids):
    return httpx.Response(
        200, json={"products": [{"id": i, "title": f"P{i}", "handle": f"p{i}", "variants": []} for i in ids]}
    )


@pytest.fixture
def mock():
    with respx.mock(assert_all_called=False) as m:
        m.get(url__regex=r"https://[^/]+/robots.txt").mock(return_value=httpx.Response(404))
        yield m


@pytest.fixture
def no_retry_sleep(monkeypatch):
    """PoliteClient's own per-request backoff, separate from the limiter's (fake) clock."""
    monkeypatch.setattr(http.time, "sleep", lambda s: None)


# --- the limiter itself, on a fake clock -------------------------------------------------------------


def test_requests_are_spaced_at_the_platform_rate():
    clock = FakeClock()
    lim = limiter(clock, rate=4.0)
    starts = []
    for _ in range(5):
        with lim.slot():
            starts.append(clock.t)
        lim.record(resp(200))
    assert [round(b - a, 6) for a, b in zip(starts, starts[1:], strict=False)] == [0.25] * 4
    assert lim.stats["requests"] == 5


def test_a_429_pauses_the_whole_platform_for_retry_after_and_slows_it():
    clock = FakeClock()
    lim = limiter(clock, rate=4.0)
    with lim.slot():
        lim.record(resp(429, "7"))
    assert lim.interval == 0.5  # half the rate
    with lim.slot():  # any store's next request waits out the cooldown
        assert clock.t == pytest.approx(1007.0)
        lim.record(resp(200))
    assert lim.stats == {
        "requests": 2,
        "rate_limited": 1,
        "cooldowns": 1,
        "challenges": 0,
        "challenge_pauses": 0,
    }
    for _ in range(200):  # successes bring the rate back, never above the configured one
        with lim.slot():
            lim.record(resp(200))
    assert lim.interval == lim.base_interval == 0.25


def test_cooldown_without_retry_after_is_the_default_and_is_capped():
    clock = FakeClock()
    lim = limiter(clock, default_cooldown=20, max_cooldown=120)
    lim.record(resp(429))
    assert lim.cooldown_until == pytest.approx(clock.t + 20)
    lim.record(resp(429, "3600"))
    assert lim.cooldown_until == pytest.approx(clock.t + 120)
    lim.record(resp(429, "1"))  # a shorter Retry-After never cuts a cooldown short
    assert lim.cooldown_until == pytest.approx(clock.t + 120)
    assert lim.stats["cooldowns"] == 1 and lim.interval == 0.5  # one cooldown, one halving


def test_retry_after_forms():
    now = datetime(2026, 10, 28, 17, 0, 0, tzinfo=UTC)
    assert retry_after_seconds("12") == 12
    assert retry_after_seconds("Wed, 28 Oct 2026 17:00:30 GMT", now=now) == 30
    assert retry_after_seconds("Wed, 28 Oct 2026 16:00:00 GMT", now=now) == 0
    assert retry_after_seconds("soon") is None and retry_after_seconds("") is None
    assert retry_after_seconds(None) is None


def test_gives_up_when_only_429s_for_too_long():
    clock = FakeClock()
    lim = limiter(clock, give_up_after=600)
    for _ in range(40):
        try:
            with lim.slot():
                lim.record(resp(429, "30"))
        except RateLimited as e:
            assert isinstance(e, FetchError)  # recorded as the roaster's fetch error, like any other
            break
    else:
        pytest.fail("never gave up")
    assert 600 <= clock.t - 1000 < 700
    with pytest.raises(RateLimited), lim.slot():  # the rest fail fast instead of waiting their own turn
        pass


def test_a_success_resets_the_give_up_timer():
    clock = FakeClock()
    lim = limiter(clock, give_up_after=60)
    for _ in range(10):
        with lim.slot():
            lim.record(resp(429, "20"))
        with lim.slot():
            lim.record(resp(200))
    assert clock.t - 1000 > 60


def test_simultaneous_429s_are_one_block_and_halve_the_rate_once():
    clock = FakeClock()
    lim = limiter(clock, rate=4.0)
    for _ in range(8):  # every request in flight answered 429 together
        lim.record(resp(429, "5"))
    assert lim.interval == 0.5
    assert lim.stats == {
        "requests": 0,
        "rate_limited": 8,
        "cooldowns": 1,
        "challenges": 0,
        "challenge_pauses": 0,
    }
    with lim.slot():
        assert clock.t == pytest.approx(1005.0)
        lim.record(resp(429, "5"))  # the next block, after the cooldown, halves it again
    assert lim.interval == 1.0 and lim.stats["cooldowns"] == 2


def test_a_cooldown_voids_reservations_made_before_it():
    clock = FakeClock()
    lim = limiter(clock, rate=4.0)
    lim._next = clock.t + 30  # as if a queue of waiters had reserved the next 30s
    lim.record(resp(429, "5"))
    with lim.slot():
        assert clock.t == pytest.approx(1005.0)


def test_430_and_503_block_like_429_and_other_errors_are_neutral():
    clock = FakeClock()
    lim = limiter(clock, rate=4.0)
    lim.record(resp(430))  # Shopify's IP-wide security block
    assert lim.cooldown_until == pytest.approx(1020.0) and lim.interval == 0.5
    lim.record(resp(403))
    lim.record(resp(500))
    assert lim.interval == 0.5 and lim._blocked_since == 1000.0  # neither counts as a success
    clock.t = 1020.0
    lim.record(resp(503, "4"))
    assert lim.cooldown_until == pytest.approx(1024.0)
    assert lim.stats == {
        "requests": 0,
        "rate_limited": 2,
        "cooldowns": 2,
        "challenges": 0,
        "challenge_pauses": 0,
    }
    lim.record(resp(404))  # a missing page is a real answer: the platform let it through
    assert lim._blocked_since is None and lim.interval < 1.0


def test_given_up_platform_probes_and_recovers():
    clock = FakeClock()
    lim = limiter(clock, give_up_after=60, probe_every=30)
    lim.record(resp(429, "10"))
    clock.t += 61
    with pytest.raises(RateLimited), lim.slot():  # tripped: fail fast
        pass
    clock.t += 10
    with pytest.raises(RateLimited), lim.slot():
        pass
    clock.t += 20
    with lim.slot():  # the probe
        lim.record(resp(429, "10"))  # still blocked
    with pytest.raises(RateLimited), lim.slot():  # still open: no second request
        pass
    clock.t += 30
    with lim.slot():  # the next probe
        lim.record(resp(200))
    for _ in range(3):  # closed again: everyone goes, at the platform rate
        with lim.slot():
            lim.record(resp(200))
    assert lim.stats["requests"] == 5


def test_slots_freed_together_do_not_release_a_burst():
    lim = PlatformLimiter("shopify", rate=10, max_concurrent=2)
    release, lock = threading.Event(), threading.Lock()
    starts: list[float] = []

    def hold():
        with lim.slot():
            release.wait()

    def one():
        with lim.slot(), lock:
            starts.append(time.monotonic())

    holders = [threading.Thread(target=hold) for _ in range(2)]
    for t in holders:
        t.start()
    time.sleep(0.3)  # both slots held
    queued = [threading.Thread(target=one) for _ in range(4)]
    for t in queued:
        t.start()
    time.sleep(0.6)  # long enough to bank several intervals, had the queue passed the rate gate first
    release.set()
    for t in holders + queued:
        t.join()
    starts.sort()
    assert min(b - a for a, b in zip(starts, starts[1:], strict=False)) >= 0.08  # 1/rate, give or take


def test_a_due_probe_during_a_cooldown_is_claimed_by_one_caller_and_the_rest_fail_fast():
    lim = PlatformLimiter("shopify", rate=100, max_concurrent=8, give_up_after=0, probe_every=0.01)
    lim.record(resp(429, "0.5"))  # tripped at once, with a cooldown still running when the probe is due
    with pytest.raises(RateLimited), lim.slot():  # the first caller after the trip schedules the probe
        pass
    time.sleep(0.05)  # the probe is due; the cooldown has ~0.45s left
    sent, failed, lock = [], [], threading.Lock()

    def one():
        try:
            with lim.slot(), lock:
                sent.append(time.monotonic())
        except RateLimited:
            with lock:
                failed.append(time.monotonic())

    threads = [threading.Thread(target=one) for _ in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sent) == 1 and len(failed) == 31
    assert sent[0] >= lim.cooldown_until  # the probe waited out the cooldown
    assert max(failed) < lim.cooldown_until  # nobody else did, holding a slot, only to fail after it


def test_concurrent_requests_are_capped():
    lim = PlatformLimiter("shopify", rate=10_000, max_concurrent=3)
    active, peak, lock = 0, 0, threading.Lock()

    def one():
        nonlocal active, peak
        with lim.slot():
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1

    threads = [threading.Thread(target=one) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 3 and lim.stats["requests"] == 12


# --- through PoliteClient and the adapters -------------------------------------------------------------


def test_a_429_on_one_store_pauses_the_others_and_both_catalogs_complete(mock, no_retry_sleep):
    clock = FakeClock()
    lim = limiter(clock, rate=1000)
    a = mock.get("https://a.com/products.json", params={"page": "1"})
    a.side_effect = [resp(429, "9"), _page(range(3))]
    mock.get("https://a.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    mock.get("https://b.com/products.json", params={"page": "1"}).mock(return_value=_page(range(10, 15)))
    mock.get("https://b.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    with PoliteClient(min_interval=0, limiters={"shopify": lim}) as c:
        assert len(fetch_catalog(c, _r("a.com"))) == 3
        t = clock.t
        assert t >= 1009  # a.com's retry waited out the cooldown its 429 started
        assert len(fetch_catalog(c, _r("b.com"))) == 5
    assert lim.stats["rate_limited"] == 1 and lim.stats["cooldowns"] == 1
    # robots.txt for both stores, a.com's two tries at page 1, page 2, and b.com's two pages (no history: a short
    # page doesn't end the catalog)
    assert lim.stats["requests"] == 2 + 2 + 1 + 2


def test_a_430_pauses_the_platform_without_the_client_sleeping_too(mock, monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(http.time, "sleep", slept.append)
    clock = FakeClock()
    lim = limiter(clock, rate=1000)
    a = mock.get("https://a.com/products.json", params={"page": "1"})
    a.side_effect = [resp(430, "9"), _page(range(3))]
    mock.get("https://a.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    with PoliteClient(min_interval=0, limiters={"shopify": lim}) as c:
        assert len(fetch_catalog(c, _r("a.com"))) == 3
    assert clock.t >= 1009  # the retry waited out the platform cooldown
    assert slept == []  # and only there: the worker didn't also sleep its own backoff
    assert lim.stats["rate_limited"] == 1 and lim.stats["cooldowns"] == 1


def test_robots_txt_gets_the_retries_and_a_429_waits_out_the_cooldown(no_retry_sleep):
    clock = FakeClock()
    lim = limiter(clock, rate=1000)
    with respx.mock as m:
        robots = m.get("https://a.com/robots.txt")
        robots.side_effect = [resp(429, "5"), httpx.Response(200, text="User-agent: *\nDisallow: /cart")]
        products = m.get("https://a.com/products.json").mock(return_value=_page([]))
        with PoliteClient(min_interval=0, limiters={"shopify": lim}) as base:
            c = base.for_platform("shopify")
            assert c.get("https://a.com/products.json").status_code == 200  # within one get()
            with pytest.raises(http.Blocked):  # the rules it got apply
                c.get("https://a.com/cart")
        assert robots.call_count == 2 and products.call_count == 1
    assert clock.t >= 1005  # the retry waited out the cooldown the 429 started


def test_robots_txt_that_never_answers_fails_fast_then_is_asked_again(monkeypatch, no_retry_sleep):
    now = [5000.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: now[0])
    with respx.mock as m:
        robots = m.get("https://a.com/robots.txt")
        robots.side_effect = [resp(500)] * 3 + [httpx.Response(404)]
        products = m.get("https://a.com/products.json").mock(return_value=_page([]))
        with PoliteClient(min_interval=0) as c:  # any client, not only a limited one
            with pytest.raises(http.RobotsUnavailable, match="answered 500") as e:
                c.get("https://a.com/products.json")
            assert isinstance(e.value, httpx.HTTPError) and not isinstance(e.value, http.Blocked)
            assert robots.call_count == 3  # the client's retries
            now[0] += 60
            with pytest.raises(http.RobotsUnavailable, match=r"answered 500 \(recently\)"):
                c.get("https://a.com/products.json")  # remembered: no new robots.txt request
            assert robots.call_count == 3 and products.call_count == 0  # nothing fetched without the rules
            now[0] += http.ROBOTS_RETRY_AFTER
            assert c.get("https://a.com/products.json").status_code == 200  # asked again: now no robots.txt
        assert robots.call_count == 4 and products.call_count == 1


def test_a_probe_without_robots_txt_records_a_status_the_next_run_retries(no_retry_sleep):
    with respx.mock as m:
        m.get(url__regex=r"https://(www\.)?a\.com/robots.txt").mock(return_value=resp(503))
        home = m.get(url__regex=r"https://(www\.)?a\.com/$").mock(return_value=httpx.Response(200))
        with PoliteClient(min_interval=0, retries=2) as c:
            assert discover.probe_one(c, "a.com")["status"] == "robots_unavailable"  # not "unreachable"
        assert home.call_count == 0


def test_store_cooldown_blocks_another_store_mid_cooldown(mock, no_retry_sleep):
    clock = FakeClock()
    lim = limiter(clock, rate=1000)
    mock.get("https://b.com/products.json").mock(return_value=_page([]))
    with PoliteClient(min_interval=0, limiters={"shopify": lim}) as c:
        lim.record(resp(429, "15"))  # as if a.com, on another worker, just got a 429
        assert fetch_catalog(c, _r("b.com")) == []
    assert clock.t >= 1015  # b.com is a different host, but the same platform


def test_other_platforms_keep_per_host_politeness_only(mock, no_retry_sleep):
    clock = FakeClock()
    lim = limiter(clock, rate=1000)
    lim.record(resp(429, "60"))  # Shopify is cooling down
    mock.get("https://w.com/wp-json/wc/store/v1/products").mock(return_value=httpx.Response(200, json=[]))
    with PoliteClient(min_interval=0, limiters={"shopify": lim}) as c:
        assert c.for_platform("woocommerce") is c
        assert fetch_catalog(c, _r("w.com", "woocommerce")) == []
        # a Shopify-hosted domain on another adapter is that adapter's: the adapter decides, not the hostname
        assert c.for_platform("generic") is c
    assert clock.t == 1000 and lim.stats["requests"] == 0


def test_persistent_429_is_a_fetch_error_and_no_partial_catalog_is_stored(lake, mock, monkeypatch):
    fake_time(monkeypatch)  # the backoffs between asks for page 2
    p1 = mock.get("https://onyx.com/products.json", params={"page": "1"}).mock(return_value=_page(range(250)))
    mock.get("https://onyx.com/products.json", params={"page": "2"}).mock(return_value=resp(429, "0"))
    out = ingest.run(lake, [_r("onyx.com")], "2026-10-26", workers=1, shopify_rps=1000, client_kw=FAST)
    # the first try and 3 backoffs, each its own error row; parked (page 1 was served, so not "refused")
    assert out["by_adapter"]["shopify"]["errors"] == 4
    assert out["failures"][-1].startswith("onyx.com: parked: page 2 still blocked after 3 backoffs")
    assert out["shopify_limiter"]["rate_limited"] == 3 * 4  # the client's 3 tries of page 2, 4 times
    assert p1.call_count == 1  # page 1 never fetched again
    assert out["deferred"] == {"page_backoffs": 3, "page_parked": 1}
    con = lake.connect()
    assert con.execute(f"select status from {lake.scan('fetches')}").fetchall() == [("error",)] * 4
    assert con.execute(f"select count(*) from {lake.scan('snapshots')}").fetchone()[0] == 0
    assert ingest.parked_path(lake, "2026-10-26", "onyx.com").exists()


def test_given_up_platform_fails_fast_as_fetch_error(mock):
    clock = FakeClock()
    lim = limiter(clock, give_up_after=60)
    lim.record(resp(429, "30"))
    clock.t += 61
    with (
        PoliteClient(min_interval=0, limiters={"shopify": lim}) as c,
        pytest.raises(FetchError, match="giving up"),
    ):
        fetch_catalog(c, _r("a.com"))
    assert not mock.calls  # not even robots.txt was asked for


def test_cli_shopify_rps_reaches_the_run(lake, monkeypatch):
    from coffeedata import cli

    seen = {}
    monkeypatch.setattr(ingest, "select_states", lambda *a, **k: ([], "full"))
    monkeypatch.setattr(
        ingest, "run", lambda lake, todo, rd, workers, mode, shopify_rps: seen.update(rps=shopify_rps)
    )
    monkeypatch.setattr(cli, "_print", lambda x: None)
    cli.main(["ingest", "--shopify-rps", "1.5"])
    assert seen == {"rps": 1.5}
    cli.main(["ingest"])
    assert seen == {"rps": ingest.SHOPIFY_RPS}  # the weekly run's ingests use the default
    for bad in ("0", "-1", "fast"):
        with pytest.raises(SystemExit):  # a usage error before anything runs, not a quiet fallback
            cli.main(["ingest", "--shopify-rps", bad])


def test_robots_txt_that_cannot_be_fetched_stops_the_crawl_too(no_retry_sleep):
    """A timeout or other network error on robots.txt is no answer about the rules either."""
    with respx.mock as m:
        m.get("https://a.com/robots.txt").mock(side_effect=httpx.ReadTimeout("slow"))
        products = m.get("https://a.com/products.json").mock(return_value=_page([]))
        with (
            PoliteClient(min_interval=0) as c,
            pytest.raises(http.RobotsUnavailable, match="ReadTimeout: slow") as e,
        ):
            c.get("https://a.com/products.json")
        assert not e.value.unreachable and products.call_count == 0
        assert isinstance(e.value.__cause__, httpx.ReadTimeout)  # the original error is kept


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ConnectTimeout("blackholed")])
def test_a_probe_of_a_host_that_is_down_is_unreachable_not_robots_unavailable(no_retry_sleep, error):
    with respx.mock as m:
        m.get(url__regex=r"https://(www\.)?a\.com/robots\.txt").mock(side_effect=error)
        with PoliteClient(min_interval=0) as c:
            assert discover.probe_one(c, "a.com")["status"] == "unreachable"


def test_a_robots_txt_redirect_to_a_dead_host_does_not_make_the_site_unreachable(no_retry_sleep):
    with respx.mock as m:
        m.get(url__regex=r"https://(www\.)?a\.com/robots\.txt").mock(
            return_value=httpx.Response(301, headers={"location": "https://cdn.dead.example/robots.txt"})
        )
        m.get("https://cdn.dead.example/robots.txt").mock(side_effect=httpx.ConnectError("refused"))
        with PoliteClient(min_interval=0) as c:
            assert discover.probe_one(c, "a.com")["status"] == "robots_unavailable"  # asked again next run


def test_redirect_checks_the_destination_robots_before_fetching():
    seen = []

    def respond(request):
        seen.append(str(request.url))
        if request.url.host == "a.com" and request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "a.com":
            return httpx.Response(302, headers={"location": "https://b.com/secret"})
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /secret\n")
        return httpx.Response(200)

    with (
        PoliteClient(min_interval=0, transport=httpx.MockTransport(respond)) as c,
        pytest.raises(http.Blocked),
    ):
        c.get("https://a.com/catalog")
    assert seen == ["https://a.com/robots.txt", "https://a.com/catalog", "https://b.com/robots.txt"]


def test_a_redirect_that_drops_the_query_keeps_our_params():
    # A WooCommerce store answering /products?per_page=100&page=1 with a bare 302 to its www host: without the
    # params the target serves its default 10 products, and the catalog silently shrinks.
    seen = []

    def respond(request):
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "a.com":
            return httpx.Response(302, headers={"location": "https://www.a.com/products"})
        return httpx.Response(200)

    with PoliteClient(min_interval=0, transport=httpx.MockTransport(respond)) as c:
        assert c.get("https://a.com/products", per_page=100, page=2).status_code == 200
    assert seen[-1] == "https://www.a.com/products?per_page=100&page=2"


def test_a_redirect_with_its_own_query_replaces_ours():
    seen = []

    def respond(request):
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/products":
            return httpx.Response(301, headers={"location": "/shop?per_page=100&page=2"})
        return httpx.Response(200)

    with PoliteClient(min_interval=0, transport=httpx.MockTransport(respond)) as c:
        assert c.get("https://a.com/products", per_page=100, page=2).status_code == 200
    assert seen[-1] == "https://a.com/shop?per_page=100&page=2"


def test_a_redirect_that_only_strips_the_query_does_not_loop():
    seen = []

    def respond(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        seen.append(str(request.url))
        if request.url.query:
            return httpx.Response(301, headers={"location": request.url.path})
        return httpx.Response(200, json={"ok": 1})

    with PoliteClient(min_interval=0, transport=httpx.MockTransport(respond)) as c:
        assert c.get_json("https://a.com/products.json", limit=1) == {"ok": 1}
    assert seen == ["https://a.com/products.json?limit=1", "https://a.com/products.json"]


def test_redirect_hops_are_spaced_and_counted(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(http.time, "monotonic", clock)
    monkeypatch.setattr(http.time, "sleep", clock.sleep)
    starts = []

    def respond(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        starts.append(clock.t)
        if request.url.path == "/one":
            return httpx.Response(302, headers={"location": "/two"})
        return httpx.Response(200)

    with PoliteClient(transport=httpx.MockTransport(respond)) as c, c.track() as stats:
        assert c.get("https://a.com/one").status_code == 200
    assert starts == [
        1001.0,
        1002.0,
    ]  # robots.txt at 1000 is spaced like any request: the first hop waits its turn
    assert stats.requests == 3 and stats.statuses[302] == 1 and stats.pages == 1


def test_robots_redirect_loop_fails_closed(no_retry_sleep):
    def respond(request):
        return httpx.Response(302, headers={"location": "/robots.txt"})

    with (
        PoliteClient(min_interval=0, transport=httpx.MockTransport(respond)) as c,
        pytest.raises(http.RobotsUnavailable, match="TooManyRedirects"),
    ):
        c.get("https://a.com/catalog")


def test_our_own_pool_timing_out_is_not_remembered_against_the_host(no_retry_sleep):
    with respx.mock as m:
        robots = m.get("https://a.com/robots.txt")
        robots.side_effect = [httpx.PoolTimeout("busy")] * 3 + [httpx.Response(404)]
        m.get("https://a.com/products.json").mock(return_value=_page([]))
        with PoliteClient(min_interval=0) as c:
            with pytest.raises(http.RobotsUnavailable, match="not sent") as e:
                c.get("https://a.com/products.json")
            assert not e.value.unreachable
            assert c.get("https://a.com/products.json").status_code == 200  # asked again at once


def test_concurrent_first_requests_to_a_host_share_one_robots_txt_request(no_retry_sleep):
    import threading

    with respx.mock as m:

        def slow_robots(request):
            threading.Event().wait(0.1)  # a slow robots.txt: the other requests arrive while it's in flight
            return httpx.Response(404)

        robots = m.get("https://a.com/robots.txt").mock(side_effect=slow_robots)
        m.get("https://a.com/products.json").mock(return_value=_page([]))
        errors: list[BaseException] = []
        with PoliteClient(min_interval=0) as c:
            go = threading.Barrier(8)

            def fetch():
                try:
                    go.wait()
                    c.get("https://a.com/products.json")
                except BaseException as e:  # noqa: BLE001 - reported below; a thread's own exception is lost
                    errors.append(e)

            threads = [threading.Thread(target=fetch) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert errors == [] and robots.call_count == 1


# --- per-host mode (prototype) -------------------------------------------------------------------------


def _from(host: str, status: int = 429, retry_after: str | None = "60") -> httpx.Response:
    return httpx.Response(
        status,
        headers={"retry-after": retry_after} if retry_after else {},
        request=httpx.Request("GET", f"https://{host}/products.json"),
    )


def test_per_host_429_pauses_only_that_store():
    clock = FakeClock()
    lim = limiter(clock, per_host=True)
    lim.record(_from("a.com"))
    assert lim.cooldown_until == 0 and lim.interval == lim.base_interval  # the platform carries on
    with lim.slot("b.com"):
        pass
    with pytest.raises(RateLimited, match="a.com asked to wait 60s"), lim.slot("a.com"):
        pass
    lim.defer = False  # the deferred pass waits instead
    with lim.slot("a.com"):
        pass
    assert clock.t >= 1060 and lim.stats["host_pauses"] == 1 and lim.stats["cooldowns"] == 0


def test_per_host_mode_pauses_the_platform_when_many_stores_block_together():
    clock = FakeClock()
    lim = limiter(clock, per_host=True, burst_hosts=3, burst_window=60)
    lim.record(_from("ok.com", 200))
    lim.record(_from("a.com"))
    clock.t += 30
    lim.record(_from("a.com"))  # the same store again is not a second store
    lim.record(_from("b.com"))
    assert lim.stats["cooldowns"] == 0
    clock.t += 29
    lim.record(_from("c.com"))  # 3 stores, 3 of the 4 that answered
    assert lim.stats["cooldowns"] == 1 and lim.cooldown_until == clock.t + 60
    assert lim.interval == lim.base_interval * 2


def test_per_host_mode_spread_out_blocks_never_pause_the_platform():
    clock = FakeClock()
    lim = limiter(clock, per_host=True, burst_hosts=3, burst_window=60)
    for i in range(20):
        lim.record(_from(f"s{i}.com"))
        clock.t += 31
    assert lim.stats["cooldowns"] == 0


def test_per_host_mode_many_blocks_among_many_answers_stay_per_store():
    clock = FakeClock()
    lim = limiter(clock, per_host=True, burst_hosts=3, burst_window=60)
    for i in range(10):
        lim.record(_from(f"ok{i}.com", 200))
    for i in range(4):
        lim.record(_from(f"s{i}.com"))  # 4 of 14 stores: a few stores' own limits, not the platform's
    assert lim.stats["cooldowns"] == 0


def test_per_host_mode_430_is_platform_wide_at_once():
    clock = FakeClock()
    lim = limiter(clock, per_host=True)
    lim.record(_from("a.com", 430, "30"))
    assert lim.stats["cooldowns"] == 1 and lim.cooldown_until == clock.t + 30


def test_deferred_round_blocks_never_pause_the_platform():
    """Live test 2026-10-31: a deferred round retries only stores already known to block, so its 429s all come
    together, and the burst detector read "5 of 5 stores blocked within 30 s" as a platform-wide block (6 false
    pauses, the rate down to 0.25 req/s)."""
    clock = FakeClock()
    lim = limiter(clock, per_host=True, burst_hosts=5, burst_window=30)
    lim.defer = False  # what ingest sets for its deferred rounds
    for i in range(5):
        lim.record(_from(f"parked{i}.com"))
    assert lim.stats["cooldowns"] == 0 and lim.interval == lim.base_interval
    assert lim.host_until["parked0.com"] == clock.t + 60  # each store still waits out its own Retry-After
    lim.defer = True  # the same five in a main pass, with nobody else answering, is a platform-wide block
    for i in range(5):
        lim.record(_from(f"main{i}.com"))
    assert lim.stats["cooldowns"] == 1


def test_retry_pass_and_repeat_blocks_never_pause_the_platform():
    """A's real crawl 2026-10-31: the --retry-failed pass asks only stores that already failed, and all 5 platform
    pauses of the run came from it ("10 of 19 stores blocked within 30s"), down to 0.38 req/s. A store's second
    block in a run (the next page after a wait, a parked store's retry) is its own limit again, too."""
    clock = FakeClock()
    lim = limiter(clock, per_host=True, burst_hosts=5, burst_window=30)
    lim.count_bursts = False  # what ingest sets for mode="retry_failed"
    for i in range(10):
        lim.record(_from(f"failed{i}.com"))
    assert lim.stats["cooldowns"] == 0 and lim.host_until["failed0.com"] == clock.t + 60
    lim.record(_from("failed0.com", 430))  # a 430 is Shopify's IP-wide block: it still pauses the platform
    assert lim.stats["cooldowns"] == 1
    clock.t += 61
    lim = limiter(clock, per_host=True, burst_hosts=5, burst_window=30)
    for i in range(4):
        lim.record(_from(f"s{i}.com"))
    clock.t += 31  # their first blocks leave the window
    for i in range(4):
        lim.record(_from(f"s{i}.com"))  # the same stores again, each on its next page
    lim.record(_from("new.com"))
    assert lim.stats["cooldowns"] == 0
    for i in range(4):
        lim.record(
            _from(f"fresh{i}.com")
        )  # five stores blocking for the first time, nobody answering: platform
    assert lim.stats["cooldowns"] == 1


def test_ingest_turns_burst_counting_off_for_a_retry_pass(lake, monkeypatch):
    seen = []
    orig = ingest.PlatformLimiter

    def spy(*a, **k):
        lim = orig(*a, **k)
        seen.append(lim)
        return lim

    monkeypatch.setattr(ingest, "PlatformLimiter", spy)
    ingest.run(lake, [], "2026-10-26", mode="retry_failed")
    ingest.run(lake, [], "2026-10-26", mode="full")
    # every limiter of a run (Shopify's and the Shopify-hosted generic stores'), alike
    assert [lim.count_bursts for lim in seen] == [False, False, True, True]


def test_a_later_job_of_the_run_never_counts_a_store_that_blocked_earlier(lake, monkeypatch):
    """A resume (the crawl job run again the same week) or crawl-retry is a new process: the stores that blocked in
    an earlier job of the run are read from fetches.blocks, so their blocks now are repeats, not first blocks. A
    store blocking for the first time still counts, and another week's blocks don't carry over."""
    now = datetime(2026, 11, 2, tzinfo=UTC)

    def blocked_once(host: str) -> ingest.Result:
        st = http.RequestStats()
        st.blocks.append(http.block_record(_from(host)))
        return ingest.Result(Roaster(roaster_id=host, name="R", host=host, platform="shopify"), now, error="429",
                             stats=st)  # fmt: skip

    for week, hosts in (("2026-11-02", [f"s{i}.com" for i in range(5)]), ("2026-10-26", ["old.com"])):
        rows = ingest.rows_for(
            [blocked_once(h) for h in hosts], datetime.fromisoformat(week).date(), "b", set()
        )
        lake.write_partition("fetches", week, f"b{week}", rows["fetches"])
    assert ingest.blocked_hosts(lake, "2026-11-02") == {f"s{i}.com" for i in range(5)}
    seen = []
    orig = ingest.PlatformLimiter

    def spy(*a, **k):
        seen.append(orig(*a, **k))
        return seen[-1]

    monkeypatch.setattr(ingest, "PlatformLimiter", spy)
    ingest.run(lake, [], "2026-11-02", mode="full")
    lim = seen[0]
    clock = FakeClock()
    lim._clock, lim._sleep = clock, clock.sleep
    for i in range(5):
        lim.record(_from(f"s{i}.com"))  # the same five stores again, in the resume
    assert lim.stats["cooldowns"] == 0
    for h in ["old.com", "n1.com", "n2.com", "n3.com", "n4.com"]:
        lim.record(_from(h))  # five stores blocking for the first time this run: platform
    assert lim.stats["cooldowns"] == 1


@pytest.fixture
def quick_defer(monkeypatch):
    """Defer any store pause over 10 ms and back off a blocked page for 10-40 ms, so Retry-After 0.05 exercises
    the page backoffs without slow tests."""
    import functools

    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    monkeypatch.setattr(ingest, "PlatformLimiter", functools.partial(PlatformLimiter, defer_after=0.01))
    monkeypatch.setattr(ingest, "DEFERRED_SPREAD", 0.0)
    monkeypatch.setattr(ingest, "PAGE_BACKOFFS", (0.01, 0.02, 0.04))


def _fetch_rows(lake):
    q = f"select roaster_id, status, error from {lake.scan('fetches')} order by roaster_id, fetched_at, status"
    return lake.connect().execute(q).fetchall()


def test_a_rate_limited_store_is_backed_off_recorded_and_recovered(lake, mock, quick_defer):
    page1 = mock.get("https://slow.com/products.json", params={"page": "1"})
    page1.side_effect = [resp(429, "0.05"), _page(range(3))]
    mock.get("https://slow.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    mock.get("https://ok.com/products.json", params={"page": "1"}).mock(return_value=_page(range(10, 12)))
    mock.get("https://ok.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    out = ingest.run(lake, [_r("slow.com"), _r("ok.com")], "2026-10-26", workers=2, shopify_rps=1000)
    assert out["deferred"] == {"page_backoffs": 1}  # a page block is backed off, not sent to a deferred round
    rows = _fetch_rows(lake)
    assert [(r, s) for r, s, _ in rows] == [("ok.com", "ok"), ("slow.com", "error"), ("slow.com", "ok")]
    assert "blocked on page 1" in rows[1][2]  # the failure is on record, not hidden by the recovery


def test_a_backed_off_stores_failure_row_is_written_before_its_retry(lake, mock, quick_defer, monkeypatch):
    """run_is_complete counts a roaster as attempted from its first fetches row: a job that dies while a store
    waits out its backoff must not leave it looking untried."""
    page1 = mock.get("https://slow.com/products.json", params={"page": "1"})
    page1.side_effect = [resp(429, "0.05"), _page(range(3))]
    mock.get("https://slow.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    seen_at_retry, calls, real = [], [], ingest.ingest_one

    def spy(client, roaster, *a):
        calls.append(roaster.roaster_id)
        if len(calls) == 2:  # the retry after the backoff
            seen_at_retry.extend(_fetch_rows(lake))
        return real(client, roaster, *a)

    monkeypatch.setattr(ingest, "ingest_one", spy)
    ingest.run(lake, [_r("slow.com")], "2026-10-26", workers=1, shopify_rps=1000)
    assert calls == ["slow.com", "slow.com"]
    assert [(r, s) for r, s, _ in seen_at_retry] == [("slow.com", "error")]


def test_a_store_that_blocks_every_attempt_ends_the_run_refused_and_parked(lake, mock, quick_defer):
    mock.get("https://bad.com/products.json").mock(return_value=resp(429, "0.05"))
    mock.get("https://ok.com/products.json", params={"page": "1"}).mock(return_value=_page(range(2)))
    mock.get("https://ok.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    out = ingest.run(lake, [_r("bad.com"), _r("ok.com")], "2026-10-26", workers=2, shopify_rps=1000)
    assert out["deferred"] == {"page_backoffs": 3, "page_parked": 1, "page_parked_never_served": 1}
    errors = [e for r, s, e in _fetch_rows(lake) if r == "bad.com"]
    assert len(errors) == 4  # the first try and 3 backoffs, one error row each; the last one says why
    assert (
        sum(
            e.startswith("refused: page 1 still blocked after 3 backoffs; crawl-retry resumes it")
            for e in errors
        )
        == 1
    )
    assert ingest.parked_path(lake, "2026-10-26", "bad.com").exists()


def test_a_store_that_served_a_page_is_parked_not_refused(lake, mock, quick_defer):
    mock.get("https://half.com/products.json", params={"page": "1"}).mock(return_value=_page(range(250)))
    mock.get("https://half.com/products.json", params={"page": "2"}).mock(return_value=resp(429, "0.05"))
    out = ingest.run(lake, [_r("half.com")], "2026-10-26", workers=1, shopify_rps=1000)
    assert out["deferred"] == {"page_backoffs": 3, "page_parked": 1}
    assert (
        sum(e.startswith("parked: page 2 still blocked after 3 backoffs") for _, _, e in _fetch_rows(lake))
        == 1
    )


def test_backoff_retries_are_not_read_as_a_platform_block(lake, mock, quick_defer, monkeypatch):
    """The live test's false trip: 6 stores 429 among 10 that answer; by their retries the answers are out of the
    burst window, the retries 429 together, and the platform must not pause (known blockers are quiet hosts)."""
    import functools

    monkeypatch.setattr(
        ingest, "PlatformLimiter", functools.partial(PlatformLimiter, defer_after=0.01, burst_window=0.2)
    )
    monkeypatch.setattr(ingest, "PAGE_BACKOFFS", (0.4, 0.4, 0.4))
    for i in range(6):
        m = mock.get(f"https://p{i}.com/products.json", params={"page": "1"})
        m.side_effect = [resp(429, "0.4"), resp(429, "0.05"), _page(range(2))]
        mock.get(f"https://p{i}.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    for i in range(10):
        mock.get(f"https://ok{i}.com/products.json", params={"page": "1"}).mock(return_value=_page(range(2)))
        mock.get(f"https://ok{i}.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    stores = [_r(f"ok{i}.com") for i in range(10)] + [_r(f"p{i}.com") for i in range(6)]
    out = ingest.run(lake, stores, "2026-10-26", workers=16, shopify_rps=1000)
    assert out["deferred"] == {"page_backoffs": 12}
    assert out["shopify_limiter"]["cooldowns"] == 0


def test_deferred_retries_are_spread_over_the_wait_window_without_holding_workers(
    lake, mock, quick_defer, monkeypatch
):
    """Timeouts still go to the deferred rounds; their retries are submitted a quarter-window apart, the main thread
    waiting in between (no worker sleeps)."""
    for i in range(4):
        m = mock.get(f"https://p{i}.com/products.json", params={"page": "1"})
        m.side_effect = [
            httpx.ReadTimeout("slow"),
            httpx.ReadTimeout("slow"),
            httpx.ReadTimeout("slow"),
            _page(range(2)),
        ]
        mock.get(f"https://p{i}.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
    clock = FakeTime()
    monkeypatch.setattr(ingest, "time", clock)
    monkeypatch.setattr(ingest, "DEFERRED_SPREAD", 60.0)
    out = ingest.run(lake, [_r(f"p{i}.com") for i in range(4)], "2026-10-26", workers=4, shopify_rps=1000)
    assert out["deferred"]["round_1"] == 4 and out["deferred"]["still_failing"] == 0
    assert clock.sleeps == [15, 15, 15]  # the first retry at once, the rest a quarter-window apart


# --- page backoff and parking (PAGINATION v2) ---------------------------------------------------------------

FAST = {"min_interval": 0}


class FakeTime:
    """ingest's clock: backoffs are slept by the main thread, so they pass instantly and are recorded."""

    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    def sleep(self, d: float) -> None:
        if d > 0:
            self.sleeps.append(round(d))
            self.t += d


def fake_time(monkeypatch) -> FakeTime:
    """ingest's clock and the Shopify limiter's (its per-store pauses), both on one fake clock."""
    import functools

    clock = FakeTime()
    monkeypatch.setattr(ingest, "time", clock)
    monkeypatch.setattr(
        ingest,
        "PlatformLimiter",
        functools.partial(PlatformLimiter, clock=clock.monotonic, sleep=lambda d: None),
    )
    return clock


def test_a_page_block_backs_off_and_resumes_at_that_page(lake, mock, monkeypatch):
    clock = fake_time(monkeypatch)
    p1 = mock.get("https://big.example/products.json", params={"limit": "250", "page": "1"}).mock(
        return_value=_page(range(250))
    )
    mock.get("https://big.example/products.json", params={"limit": "250", "page": "2"}).mock(
        side_effect=[resp(429, "60"), _page(range(250, 300))]
    )
    mock.get("https://big.example/products.json", params={"limit": "250", "page": "3"}).mock(
        return_value=_page([])
    )
    out = ingest.run(lake, [_r("big.example")], "2026-10-26", workers=2, shopify_rps=1000, client_kw=FAST)
    assert p1.call_count == 1  # never restarted from page 1
    assert clock.sleeps == [60]  # one backoff of max(Retry-After 60, 60 s), slept by the main thread
    con = lake.connect()
    rows = con.execute(
        f"select status, products from {lake.scan('fetches')} order by fetched_at, status"
    ).fetchall()
    assert sorted(rows) == [
        ("error", 0),
        ("ok", 300),
    ]  # the blocked try is its own error row, then the whole catalog
    assert con.execute(f"select count(*) from {lake.scan('snapshots')}").fetchone()[0] == 300
    assert out["deferred"] == {"page_backoffs": 1}


@pytest.mark.parametrize("retry_after, waits", [("5", [60, 120, 240]), ("90", [90, 120, 240])])
def test_page_backoffs_are_max_of_retry_after_and_60_120_240_then_the_store_is_parked(
    lake, mock, monkeypatch, retry_after, waits
):
    clock = fake_time(monkeypatch)
    mock.get("https://wall.example/products.json", params={"page": "1"}).mock(return_value=_page(range(250)))
    mock.get("https://wall.example/products.json", params={"page": "2"}).mock(
        return_value=resp(429, retry_after)
    )
    out = ingest.run(
        lake, [_r("wall.example")], "2026-10-26", workers=1, shopify_rps=1000, client_kw=FAST | {"retries": 1}
    )
    assert clock.sleeps == waits
    assert out["deferred"]["page_parked"] == 1


def test_a_store_in_page_backoff_at_the_deadline_is_parked_not_dropped(lake, mock, monkeypatch):
    """Its next try would come due after the deadline: it is parked with its pages for crawl-retry (not counted as
    never started) as soon as that is known, instead of the run idling to the deadline (PR #98: a backoff is never
    scheduled past the deadline)."""
    clock = fake_time(monkeypatch)
    mock.get("https://wall.example/products.json", params={"page": "1"}).mock(return_value=_page(range(250)))
    mock.get("https://wall.example/products.json", params={"page": "2"}).mock(return_value=resp(429, "60"))
    out = ingest.run(
        lake, [_r("wall.example")], "2026-10-26", workers=1, shopify_rps=1000, client_kw=FAST | {"retries": 1},
        deadline_s=90,
    )  # fmt: skip
    # the first backoff; the 120 s one would end past the deadline: parked at once
    assert clock.sleeps == [60]
    assert out["skipped_deadline"] == 0
    assert out["deferred"] == {"page_backoffs": 1, "page_parked": 1, "page_parked_at_deadline": 1}
    # a deadline stop: the pass ends `deadline`, though no store was left unstarted (connectors.end_status)
    assert out["parked_at_deadline"] == 1 and end_status(out) == "deadline"
    parked = ingest.load_parked(lake, "2026-10-26")
    assert parked["wall.example"]["page"] == 2 and len(parked["wall.example"]["items"]) == 250


@pytest.mark.parametrize("others_pending", [False, True])
def test_a_suspect_held_for_the_lane_in_page_backoff_at_the_deadline_is_parked(
    lake, mock, monkeypatch, others_pending
):
    """A suspect (crashguard) that backed off on page 2 comes due while the one-at-a-time lane is busy, so it waits
    in `held`; when the deadline passes it is parked with its pages, as a store waiting in `pending` is, not dropped
    as never started. others_pending: whether another store is still pending at the deadline (the in-loop stop)
    or not (the stop after the round)."""
    clock = fake_time(monkeypatch)
    real_wait = ingest.wait_any
    # the main loop polls (in real time) while the lane's fetch runs, so it sees the fake clock move meanwhile
    monkeypatch.setattr(
        ingest, "wait_any", lambda fs, timeout=None, return_when=None: real_wait(fs, 0.02, return_when)
    )
    mock.get("https://wall.example/products.json", params={"page": "1"}).mock(return_value=_page(range(250)))
    mock.get("https://wall.example/products.json", params={"page": "2"}).mock(return_value=resp(429, "60"))

    def slow(
        request,
    ):  # the lane's other suspect: still running when wall's backoff ends, then past the deadline
        clock.t += 70
        time.sleep(0.3)
        clock.t += 30
        return _page([])

    mock.get("https://slow.example/products.json", params={"page": "1"}).mock(side_effect=slow)
    stores = [_r("wall.example"), _r("slow.example")]
    if others_pending:  # a non-suspect whose own backoff (Retry-After 600) is due after the deadline
        mock.get("https://late.example/products.json", params={"page": "1"}).mock(
            return_value=_page(range(250))
        )
        mock.get("https://late.example/products.json", params={"page": "2"}).mock(
            return_value=resp(429, "600")
        )
        stores.append(_r("late.example"))
    out = ingest.run(
        lake, stores, "2026-10-26", workers=4, shopify_rps=1000, client_kw=FAST | {"retries": 1}, deadline_s=90,
        suspects={"wall.example", "slow.example"},
    )  # fmt: skip
    assert out["skipped_deadline"] == 0
    parked = ingest.load_parked(lake, "2026-10-26")
    assert parked["wall.example"]["page"] == 2 and len(parked["wall.example"]["items"]) == 250
    assert out["deferred"]["page_parked_at_deadline"] == 1 + others_pending
    assert out["parked_at_deadline"] == 1 + others_pending and end_status(out) == "deadline"
    assert sorted(parked) == sorted({"wall.example"} | ({"late.example"} if others_pending else set()))


def test_crawl_retry_resumes_a_parked_store_from_its_page(lake, mock, monkeypatch):
    fake_time(monkeypatch)
    p1 = mock.get("https://wall.example/products.json", params={"page": "1"}).mock(
        return_value=_page(range(250))
    )
    p2 = mock.get("https://wall.example/products.json", params={"page": "2"}).mock(
        return_value=resp(429, "60")
    )
    mock.get("https://wall.example/products.json", params={"page": "3"}).mock(return_value=_page([]))
    kw = {"workers": 1, "shopify_rps": 1000, "client_kw": FAST | {"retries": 1}}
    ingest.run(lake, [_r("wall.example")], "2026-10-26", **kw)
    assert p1.call_count == 1 and p2.call_count == 4
    # the later retry job: the parked stores, from the run's own files, continue at page 2
    monkeypatch.setattr(
        ingest.registry,
        "current",
        lambda lake: [ingest.registry.RoasterState(_r("wall.example"), "active", None)],
    )
    states, resume = ingest.select_parked(lake, "2026-10-26")
    assert [s.roaster.roaster_id for s in states] == ["wall.example"] and resume["wall.example"]["page"] == 2
    p2.mock(return_value=_page(range(250, 255)))
    ingest.run(lake, states, "2026-10-26", mode="retry_failed", resume=resume, **kw)
    assert p1.call_count == 1  # still never asked again
    con = lake.connect()
    assert con.execute(f"select products from {lake.scan('fetches')} where status = 'ok'").fetchall() == [
        (255,)
    ]
    assert not ingest.parked_path(lake, "2026-10-26", "wall.example").exists()
    assert ingest.select_parked(lake, "2026-10-26") == ([], {})


@pytest.mark.parametrize("status", [401, 403])
def test_401_403_are_blocked_never_backed_off_or_deferred(lake, mock, monkeypatch, status):
    clock = fake_time(monkeypatch)
    route = mock.get("https://no.example/products.json").mock(return_value=resp(status))
    out = ingest.run(
        lake, [_r("no.example")], "2026-10-26", workers=1, shopify_rps=1000, client_kw=FAST | {"retries": 1}
    )
    assert route.call_count == 1 and clock.sleeps == []
    assert out["failures"] == [f"no.example: StoreBlocked: blocked: HTTP {status} on page 1 of no.example"]
    assert out["deferred"] == {}  # no deferred round, no backoff, not parked
    assert not ingest.parked_path(lake, "2026-10-26", "no.example").exists()


def test_a_430_is_a_pause_backed_off_and_asked_again_not_a_refusal(lake, mock, monkeypatch):
    """The owner: no store is given up on after a 430 (Shopify's IP-wide block). Its page is backed off and asked
    again, like a 429's; only a 401 or 403 is a refusal."""
    clock = fake_time(monkeypatch)
    page1 = mock.get("https://busy.example/products.json", params={"page": "1"})
    page1.side_effect = [resp(430), _page(range(2))]
    mock.get("https://busy.example/products.json", params={"page": "2"}).mock(return_value=_page([]))
    out = ingest.run(
        lake, [_r("busy.example")], "2026-10-26", workers=1, shopify_rps=1000, client_kw=FAST | {"retries": 1}
    )
    assert out["products"] == 2  # served after the backoff; the only error row is the backoff's own
    assert [f.split(": ")[1] for f in out["failures"]] == ["backoff 1 of 3 (60s, then page 1 again)"]
    assert out["deferred"]["page_backoffs"] == 1 and clock.sleeps and clock.sleeps[0] >= 60


def test_products_json_asks_for_the_shopify_maximum_page_size(mock):
    from coffeedata.adapters import shopify

    route = mock.get("https://one.example/products.json").mock(side_effect=[_page(range(3)), _page([])])
    with PoliteClient(min_interval=0) as c:
        fetch_catalog(c, _r("one.example"))
    assert shopify.PAGE_LIMIT == 250 and all(
        call.request.url.params["limit"] == "250" for call in route.calls
    )


@pytest.mark.parametrize(
    "known, asks_page_2",
    [(None, True), (41, True), (40, False), (12, False)],
)
def test_a_short_page_ends_the_catalog_only_once_its_known_size_is_reached(mock, known, asks_page_2):
    """No history, or fewer products so far than the store's latest ok fetch had: keep paginating to the empty page
    (Shopify's short pages can have more behind them). At or past its known size: the short page is the last."""
    p1 = mock.get("https://small.example/products.json", params={"page": "1"}).mock(
        return_value=_page(range(40))
    )
    p2 = mock.get("https://small.example/products.json", params={"page": "2"}).mock(return_value=_page([]))
    with PoliteClient(min_interval=0) as c:
        assert len(fetch_catalog(c, _r("small.example"), known_products=known)) == 40
    assert p1.call_count == 1 and p2.call_count == int(asks_page_2)


def test_ingest_passes_each_stores_last_known_product_count(lake, mock):
    """ingest.run reads it from the store's latest ok fetch: the second week skips the empty end page."""
    p1 = mock.get("https://small.example/products.json", params={"page": "1"}).mock(
        return_value=_page(range(40))
    )
    p2 = mock.get("https://small.example/products.json", params={"page": "2"}).mock(return_value=_page([]))
    ingest.run(lake, [_r("small.example")], "2026-10-26", workers=1, shopify_rps=1000, client_kw=FAST)
    assert (p1.call_count, p2.call_count) == (1, 1)  # no history: to the empty page
    assert ingest.known_products(lake) == {"small.example": 40}
    ingest.run(lake, [_r("small.example")], "2026-11-02", workers=1, shopify_rps=1000, client_kw=FAST)
    assert (p1.call_count, p2.call_count) == (2, 1)  # 40 known, 40 fetched: page 1 was the last


def test_a_repull_reads_the_whole_catalog_not_up_to_its_suspect_count(lake, mock):
    """A suspect re-fetch (the fetch-health check's refetch): the latest complete ok fetch is this week's short one,
    so its count must not end the re-fetch at the same truncation; it paginates to the empty page."""
    p1 = mock.get("https://small.example/products.json", params={"page": "1"}).mock(
        return_value=_page(range(40))
    )
    p2 = mock.get("https://small.example/products.json", params={"page": "2"}).mock(return_value=_page([]))
    ingest.run(lake, [_r("small.example")], "2026-10-26", workers=1, shopify_rps=1000, client_kw=FAST)
    assert ingest.known_products(lake) == {"small.example": 40}
    ingest.run(lake, [_r("small.example")], "2026-11-02", workers=1, shopify_rps=1000, client_kw=FAST,
               refetch={"small.example"})  # fmt: skip
    assert (p1.call_count, p2.call_count) == (2, 2)  # no known count: to the empty page again


def test_exactly_250_on_the_last_page_costs_one_more_request(mock):
    p1 = mock.get("https://full.example/products.json", params={"page": "1"}).mock(
        return_value=_page(range(250))
    )
    p2 = mock.get("https://full.example/products.json", params={"page": "2"}).mock(
        return_value=_page(range(250, 500))
    )
    p3 = mock.get("https://full.example/products.json", params={"page": "3"}).mock(return_value=_page([]))
    p4 = mock.get("https://full.example/products.json", params={"page": "4"}).mock(return_value=_page([]))
    with PoliteClient(min_interval=0) as c:
        assert len(fetch_catalog(c, _r("full.example"))) == 500
    assert (p1.call_count, p2.call_count, p3.call_count, p4.call_count) == (1, 1, 1, 0)


def test_a_parked_stores_progress_keeps_its_descriptions(lake):
    from coffeedata.models import CatalogItem

    it = CatalogItem(roaster_id="x.com", product_id="1", handle="h", url="u", title="C", platform="shopify",
                     body_text="Washed, 1,900 m.")  # fmt: skip
    ingest.save_parked(lake, "2026-10-26", "x.com", {"page": 2, "items": [it]})
    back = ingest.load_parked(lake, "2026-10-26")["x.com"]["items"][0]
    assert back.body_text == "Washed, 1,900 m." and back.body_hash == it.body_hash
