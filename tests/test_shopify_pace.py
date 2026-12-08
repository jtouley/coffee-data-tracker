"""Run 2026-12-07: at 3 requests/s, Cloudflare in front of Shopify began answering 429 + `cf-mitigated: challenge`
10 minutes into the crawl and kept challenging our IP for ~10 minutes, while the limiter kept starting ~10 new stores
a minute, each one refused (114 on robots.txt). The pace is halved, the first challenge stops every Shopify request
for CHALLENGE_PAUSE and halves the pace again for the rest of the run, and a challenge stays a refusal: never asked
again, a catalog page's included."""

import functools

import httpx
import pytest
import respx

from coffeedata import connectors, http, ingest, ratelimit, registry, screen
from coffeedata.adapters import fetch_catalog
from coffeedata.http import PoliteClient
from coffeedata.models import Roaster
from coffeedata.ratelimit import CHALLENGE_PAUSE, PlatformLimiter, RateLimited
from tests.test_ratelimit import FAST, FakeClock, FakeTime, _page

CF = {"server": "cloudflare", "cf-mitigated": "challenge", "content-type": "text/html; charset=UTF-8"}


def _r(host: str) -> Roaster:
    return Roaster(roaster_id=host, name="R", host=host, platform="shopify")


def _challenge(host: str, path: str = "/robots.txt", status: int = 429) -> httpx.Response:
    return httpx.Response(
        status, headers=CF, text="<html>", request=httpx.Request("GET", f"https://{host}{path}")
    )


def _ok(host: str) -> httpx.Response:
    return httpx.Response(200, request=httpx.Request("GET", f"https://{host}/products.json"))


def _limiter(clock: FakeClock, rate: float = ratelimit.SHOPIFY_RPS, **kw) -> PlatformLimiter:
    kw = {"challenge_pause": CHALLENGE_PAUSE} | kw  # Shopify's (connectors.Connector.challenge_pause)
    return PlatformLimiter(
        "shopify", rate=rate, max_concurrent=8, clock=clock, sleep=clock.sleep, per_host=True, **kw
    )


def paced_time(monkeypatch) -> FakeTime:
    """ingest's clock and the Shopify limiter's on one fake clock that the limiter's waits advance."""
    clock = FakeTime()
    monkeypatch.setattr(ingest, "time", clock)
    monkeypatch.setattr(
        ingest,
        "PlatformLimiter",
        functools.partial(PlatformLimiter, clock=clock.monotonic, sleep=clock.sleep),
    )
    return clock


@pytest.fixture(autouse=True)
def no_client_sleep(monkeypatch):
    monkeypatch.setenv("COFFEEDATA_EGRESS_IP", "203.0.113.9")
    monkeypatch.setattr(http.time, "sleep", lambda s: None)


# --- the pace ------------------------------------------------------------------------------------------------------


def test_the_shopify_pace_is_half_the_one_cloudflare_challenged():
    assert ratelimit.SHOPIFY_RPS == 1.5  # was 3.0; only ever lowered without a new measurement
    assert ratelimit.SHOPIFY_CONCURRENCY == 8
    assert connectors.CONNECTORS["shopify"].rps == ratelimit.SHOPIFY_RPS
    assert connectors.CONNECTORS["shopify"].workers == 32
    assert ingest.run.__defaults__ is not None and ratelimit.SHOPIFY_RPS in ingest.run.__defaults__


def test_the_slower_pace_still_finishes_well_inside_the_crawl_window():
    """~1,200 stores at the 2.2 requests a store measured (robots.txt and ~1.2 pages) in 11-09 to 12-07's runs."""
    minutes = 1200 * 2.2 / ratelimit.SHOPIFY_RPS / 60
    assert 25 < minutes < 35
    assert minutes < connectors.CONNECTORS["shopify"].deadline_min / 4
    # one challenge pause, then the rest at half the pace, still fits
    assert CHALLENGE_PAUSE / 60 + 2 * minutes < connectors.CONNECTORS["shopify"].deadline_min / 2


def test_the_challenge_pause_never_makes_the_limiter_give_up():
    assert 600 <= CHALLENGE_PAUSE < PlatformLimiter("shopify", rate=1.0, max_concurrent=1).give_up_after


def test_requests_are_spaced_at_the_new_pace():
    clock = FakeClock()
    lim = _limiter(clock)
    starts = []
    for _ in range(4):
        with lim.slot("a.com"):
            starts.append(clock.t)
        lim.record(_ok("a.com"))
    assert [round(b - a, 6) for a, b in zip(starts, starts[1:], strict=False)] == [round(1 / 1.5, 6)] * 3


# --- the limiter slows itself on a challenge (fake clock) ----------------------------------------------------------


def test_a_challenge_pauses_every_store_and_halves_the_pace_for_the_rest_of_the_run():
    clock = FakeClock()
    lim = _limiter(clock)
    base = lim.base_interval
    lim.record(_challenge("a.com"))
    assert lim.cooldown_until == clock.t + CHALLENGE_PAUSE
    assert lim.base_interval == base * 2 and lim.interval == base * 2
    with lim.slot("b.com"):  # another store waits out the whole pause
        assert clock.t == pytest.approx(1000 + CHALLENGE_PAUSE)
    lim.record(_ok("b.com"))
    for _ in range(50):  # successes never take it back above half the pace
        with lim.slot("b.com"):
            pass
        lim.record(_ok("b.com"))
    assert lim.interval == base * 2
    assert lim.stats["challenges"] == 1 and lim.stats["challenge_pauses"] == 1
    assert lim.stats["rate_limited"] == 1  # a 429 still counts as one


def test_challenges_in_flight_with_the_first_are_one_pause():
    clock = FakeClock()
    lim = _limiter(clock)
    base = lim.base_interval
    for host in ("a.com", "b.com", "c.com"):
        lim.record(_challenge(host))
        clock.t += 0.5
    assert lim.stats["challenge_pauses"] == 1 and lim.base_interval == base * 2
    assert lim.cooldown_until == 1000 + CHALLENGE_PAUSE  # not pushed later by the ones in flight


def test_a_challenge_after_the_pause_pauses_again_and_halves_again_down_to_the_floor():
    clock = FakeClock()
    lim = _limiter(clock)
    base = lim.base_interval
    for n in range(1, 6):
        lim.record(_challenge(f"s{n}.com", "/products.json"))
        assert lim.stats["challenge_pauses"] == n
        with lim.slot(f"t{n}.com"):  # never a RateLimited: the pause isn't counted as being blocked
            pass
    assert lim.base_interval == lim.max_interval == base * 8  # rate / max_slowdown, as for 429s


def test_a_challenge_on_any_status_pauses_and_a_challenge_is_never_a_success():
    clock = FakeClock()
    lim = _limiter(clock)
    lim.interval = 4.0
    for r in (_challenge("a.com", status=403), _challenge("b.com", status=200)):
        lim.record(r)
    assert lim.stats["challenge_pauses"] == 1 and lim.stats["rate_limited"] == 0
    assert lim.interval == 4.0 and not lim._answered


def test_a_plain_429_is_still_one_stores_pause_not_a_challenge_pause():
    clock = FakeClock()
    lim = _limiter(clock)
    lim.record(
        httpx.Response(429, headers={"retry-after": "60"}, request=httpx.Request("GET", "https://a.com/x"))
    )
    assert lim.cooldown_until == 0 and lim.stats["challenge_pauses"] == 0 and lim.stats["host_pauses"] == 1


def test_a_challenge_pause_can_be_turned_off_for_a_limiter():
    clock = FakeClock()
    lim = _limiter(clock, challenge_pause=0)
    lim.record(_challenge("a.com"))
    assert lim.cooldown_until == 0 and lim.stats["challenges"] == 1 and lim.stats["challenge_pauses"] == 0


# --- through the client and ingest (respx) -------------------------------------------------------------------------


def test_a_robots_txt_challenge_pauses_the_next_store_and_is_never_asked_again():
    clock = FakeClock()
    lim = _limiter(clock, rate=1000)
    with respx.mock(assert_all_called=False) as m:
        a_robots = m.get("https://a.com/robots.txt").mock(return_value=_challenge("a.com"))
        a_page = m.get("https://a.com/products.json")
        m.get("https://b.com/robots.txt").mock(return_value=httpx.Response(404))
        m.get("https://b.com/products.json", params={"page": "1"}).mock(return_value=_page(range(3)))
        m.get("https://b.com/products.json", params={"page": "2"}).mock(return_value=_page([]))
        with PoliteClient(min_interval=0, limiters={"shopify": lim}) as c:
            with pytest.raises(http.FetchError) as e:
                fetch_catalog(c, _r("a.com"))
            assert http.challenged(e.value)
            assert clock.t == 1000  # the challenged store waits for nothing: it is done
            assert len(fetch_catalog(c, _r("b.com"))) == 3
            assert clock.t >= 1000 + CHALLENGE_PAUSE  # b.com's first request waited out the pause
            with pytest.raises(http.FetchError):  # asked for again in the same pass: robots.txt stays unasked
                fetch_catalog(c, _r("a.com"))
    assert a_robots.call_count == 1 and a_page.call_count == 0
    assert lim.stats["challenge_pauses"] == 1


def _challenged_catalog(lake, monkeypatch, page: int):
    paced_time(monkeypatch)
    with respx.mock(assert_all_called=False) as m:
        m.get("https://cf.example/robots.txt").mock(return_value=httpx.Response(404))
        first = m.get("https://cf.example/products.json", params={"page": "1"})
        first.mock(
            return_value=_page(range(250)) if page == 2 else _challenge("cf.example", "/products.json")
        )
        second = m.get("https://cf.example/products.json", params={"page": "2"})
        second.mock(return_value=_challenge("cf.example", "/products.json"))
        out = ingest.run(
            lake,
            [_r("cf.example")],
            "2026-12-07",
            workers=1,
            shopify_rps=1000,
            client_kw=FAST | {"retries": 3},
        )
    rows = lake.connect().execute(f"select status, error, products from {lake.scan('fetches')}").fetchall()
    return out, (first.call_count, second.call_count), rows


def test_a_challenged_first_catalog_page_is_a_refusal_never_backed_off_or_deferred(lake, monkeypatch):
    """Run 2026-12-07: 10 stores' products.json pages were challenged and backed off as page blocks, then asked again
    13 minutes later (on main this test asks the page 4 times). A challenge is a refusal: one request, no backoff,
    no deferred round, nothing parked."""
    out, calls, rows = _challenged_catalog(lake, monkeypatch, page=1)
    assert calls == (1, 0)
    assert out["deferred"] == {}  # no page backoff, no deferred round
    assert not ingest.parked_path(lake, "2026-12-07", "cf.example").exists()
    assert len(out["failures"]) == 1 and "PageBlocked" not in out["failures"][0]
    assert out["first_contact"]["refused"] == 1
    assert out["shopify_limiter"]["challenge_pauses"] == 1
    assert len(rows) == 1 and rows[0][0] == "error" and rows[0][1].startswith("[challenge_429] ")


def test_a_challenge_on_a_later_page_keeps_the_pages_read_as_a_partial_and_never_asks_again(
    lake, monkeypatch
):
    out, calls, rows = _challenged_catalog(lake, monkeypatch, page=2)
    assert calls == (1, 1)  # the challenged page is asked once
    assert out["deferred"] == {} and out["failures"] == []
    assert not ingest.parked_path(lake, "2026-12-07", "cf.example").exists()  # nothing to resume from
    assert out["products"] == 250 and out["partial"] == 1
    assert out["first_contact"]["refused"] == 0  # it served a page
    assert len(rows) == 1 and rows[0][0] == "ok" and "challenged on page 2" in rows[0][1]


def test_a_challenge_mid_run_holds_the_other_stores_back_instead_of_refusing_them(lake, monkeypatch):
    """The 2026-12-07 shape: one store's robots.txt is challenged; the stores after it wait out the pause and are
    read, instead of each being challenged in turn."""
    clock = paced_time(monkeypatch)
    hosts = [f"s{i}.example" for i in range(4)]
    with respx.mock(assert_all_called=False) as m:
        m.get("https://s0.example/robots.txt").mock(return_value=_challenge("s0.example"))
        for h in hosts[1:]:
            m.get(f"https://{h}/robots.txt").mock(return_value=httpx.Response(404))
            m.get(f"https://{h}/products.json", params={"page": "1"}).mock(return_value=_page(range(2)))
            m.get(f"https://{h}/products.json", params={"page": "2"}).mock(return_value=_page([]))
        out = ingest.run(
            lake, [_r(h) for h in hosts], "2026-12-07", workers=1, shopify_rps=1000, client_kw=FAST
        )
    assert out["first_contact"] == out["first_contact"] | {"stores": 4, "refused": 1}
    assert out["products"] == 6
    assert out["shopify_limiter"]["challenge_pauses"] == 1
    assert clock.t >= 1000 + CHALLENGE_PAUSE  # the others waited


def test_the_challenge_pause_is_never_a_reason_to_fail_the_waiting_stores(lake, monkeypatch):
    """RateLimited (the limiter giving up) would refuse every waiting store without a request: the pause alone
    never gets there."""
    paced_time(monkeypatch)
    with respx.mock(assert_all_called=False) as m:
        m.get("https://s0.example/robots.txt").mock(return_value=_challenge("s0.example"))
        for h in ("s1.example", "s2.example"):
            m.get(f"https://{h}/robots.txt").mock(return_value=httpx.Response(404))
            m.get(f"https://{h}/products.json").mock(return_value=_page([]))
        out = ingest.run(
            lake,
            [_r(h) for h in ("s0.example", "s1.example", "s2.example")],
            "2026-12-07",
            workers=3,
            shopify_rps=1000,
            client_kw=FAST,
        )
    assert not any(RateLimited.__name__ in f for f in out["failures"])
    assert [f.split(":")[0] for f in out["failures"]] == ["s0.example"]


# --- the deadline and the give-up clock (review findings 2 and 3) --------------------------------------------------


def test_a_pause_that_ends_past_the_deadline_is_not_waited_out():
    """Challenged at t=1000, deadline 60 s later: the next request stops at once (DeadlineReached), instead of
    sleeping to t=1840 and only then finding the deadline gone."""
    clock = FakeClock()
    lim = _limiter(clock, rate=1000)
    lim.record(_challenge("a.com"))
    with respx.mock(assert_all_called=False) as m:
        robots = m.get("https://b.com/robots.txt").mock(return_value=httpx.Response(404))
        with (
            PoliteClient(min_interval=0, limiters={"shopify": lim}, deadline_s=60) as c,
            pytest.raises(Exception) as e,
        ):
            fetch_catalog(c, _r("b.com"))
    assert ingest.stopped_by_deadline(e.value)
    assert clock.t == 1000 and clock.sleeps == []  # never slept into the pause
    assert robots.call_count == 0


def test_the_limiter_raises_deadline_reached_before_sleeping_past_it():
    clock = FakeClock()
    lim = _limiter(clock)
    lim.record(_challenge("a.com"))
    with pytest.raises(http.DeadlineReached), lim.slot("b.com", within=60):
        pass
    assert clock.t == 1000
    with lim.slot("b.com", within=CHALLENGE_PAUSE + 1):  # a deadline after the pause: waited out as before
        pass
    assert clock.t == 1000 + CHALLENGE_PAUSE


def test_time_queued_for_a_slot_never_moves_the_deadline_later():
    """Final review: deadline at t=1900, 800 s queued for a slot, a challenge at t=1800 (its pause ends at t=2640).
    The worker stops when the slot comes (t=1800), not at the pause's end."""
    clock = FakeClock()
    lim = _limiter(clock)

    class QueuedSem:  # the other workers hold the slots for 800 s, and one of them is challenged meanwhile
        def acquire(self) -> None:
            clock.t += 800
            lim.record(_challenge("a.com"))

        def release(self) -> None:
            pass

    lim._sem = QueuedSem()  # type: ignore[assignment]
    with pytest.raises(http.DeadlineReached), lim.slot("b.com", within=900):
        pass
    assert clock.t == 1800 and clock.sleeps == []


def test_time_waiting_out_a_stores_pause_never_moves_the_deadline_later():
    """The same through the store's own pause: deadline at t=1120, the store paused until t=1100, the platform's
    challenge pause until t=1150. The worker stops at t=1100, not at t=1150."""
    clock = FakeClock()
    lim = _limiter(clock, challenge_pause=150)
    lim.defer = False  # a deferred round: the store's pause is waited out in the worker
    lim.record(_challenge("a.com"))
    lim.host_until["b.com"] = 1100.0
    with pytest.raises(http.DeadlineReached), lim.slot("b.com", within=120):
        pass
    assert clock.t == 1100 and clock.sleeps == [100.0]


def test_a_run_challenged_near_its_deadline_ends_at_the_deadline_not_after_the_pause(lake, monkeypatch):
    clock = paced_time(monkeypatch)
    with respx.mock(assert_all_called=False) as m:
        m.get("https://s0.example/robots.txt").mock(return_value=_challenge("s0.example"))
        m.get("https://s1.example/robots.txt").mock(return_value=httpx.Response(404))
        m.get("https://s1.example/products.json").mock(return_value=_page([]))
        ingest.run(
            lake,
            [_r("s0.example"), _r("s1.example")],
            "2026-12-07",
            workers=1,
            shopify_rps=1000,
            client_kw=FAST,
            deadline_s=120,
        )
    assert clock.t < 1000 + CHALLENGE_PAUSE


def test_a_block_before_the_challenge_never_makes_the_pause_give_up():
    """A 430 at t=1000 (the give-up clock starts), then a challenge from a request in flight at t=1070: the waiting
    stores are asked after the pause (t=1910), not failed with RateLimited for having been blocked 910 s."""
    clock = FakeClock()
    lim = _limiter(clock)
    lim.record(
        httpx.Response(430, headers={"retry-after": "30"}, request=httpx.Request("GET", "https://a.com/x"))
    )
    clock.t = 1070
    lim.record(_challenge("b.com"))
    with lim.slot("c.com"):  # no RateLimited
        pass
    assert clock.t == pytest.approx(1070 + CHALLENGE_PAUSE)
    lim.record(_ok("c.com"))
    assert lim._blocked_since is None


# --- Shopify only (review finding 4) -------------------------------------------------------------------------------


def test_only_shopify_pauses_on_a_challenge():
    assert connectors.CONNECTORS["shopify"].challenge_pause == CHALLENGE_PAUSE
    assert all(c.challenge_pause == 0 for n, c in connectors.CONNECTORS.items() if n != "shopify")
    assert ratelimit.CHALLENGE_PAUSES == {"shopify": CHALLENGE_PAUSE}
    assert PlatformLimiter("x", rate=1.0, max_concurrent=1).challenge_pause == 0  # off unless asked for
    assert screen.client().limiters["shopify"].challenge_pause == 0  # the screen keeps its behaviour


def test_squarespaces_limiter_treats_a_challenge_as_before(lake, monkeypatch):
    """No pause, no halving: a 429 challenge is one store's block, a 202 or 403 one is neutral."""
    seen: dict = {}
    real = ingest.PlatformLimiter

    def spy(name, **kw):
        seen[name] = real(name, **kw)
        return seen[name]

    monkeypatch.setattr(ingest, "PlatformLimiter", spy)
    ingest.run(lake, [], "2026-12-07", workers=1, platform_rps={"squarespace": 2.0},
               challenge_pauses={"squarespace": connectors.CONNECTORS["squarespace"].challenge_pause})  # fmt: skip
    sq = seen["squarespace"]
    assert sq.challenge_pause == 0 and seen["shopify"].challenge_pause == 0
    sq.record(_challenge("sq.example"))
    sq.record(_challenge("sq2.example", status=403))
    assert sq.cooldown_until == 0 and sq.stats["challenge_pauses"] == 0
    assert sq.stats["host_pauses"] == 1 and sq.stats["rate_limited"] == 1  # the 429 as a block, as on main


@pytest.mark.parametrize("connector", ["shopify", "squarespace"])
def test_every_pass_builds_the_limiter_with_its_connectors_pause(lake, monkeypatch, connector):
    """The crawl (and its resume slot, the same job) and crawl-retry: Shopify's limiter pauses, Squarespace's not."""
    made: dict[str, list[PlatformLimiter]] = {}
    real = ingest.PlatformLimiter

    def spy(name, **kw):
        made.setdefault(name, []).append(real(name, **kw))
        return made[name][-1]

    monkeypatch.setattr(ingest, "PlatformLimiter", spy)
    monkeypatch.setattr(lake, "publish", lambda *a, **k: None)
    store = Roaster(roaster_id="one.example", name="R", host="one.example", platform=connector)
    monkeypatch.setattr(
        registry, "current", lambda lake, *a, **k: [registry.RoasterState(store, "active", None)]
    )
    ingest.save_parked(connectors.PartitionLake(lake, connector, "2026-12-07"), "2026-12-07", "one.example",
                       {"page": 2, "items": []})  # fmt: skip
    with respx.mock(assert_all_called=False) as m:
        m.get(url__regex=r"https://one\.example/.*").mock(return_value=httpx.Response(404))
        connectors.crawl(lake, connector, "2026-12-07")
        connectors.crawl_retry(lake, connector, "2026-12-07")
    pause = CHALLENGE_PAUSE if connector == "shopify" else 0.0
    # crawl-retry builds no Squarespace limiter (it passes no platform_rps): only Shopify's twice
    assert len(made[connector]) == (2 if connector == "shopify" else 1)
    assert all(lim.challenge_pause == pause for lim in made[connector])
    assert all(lim.challenge_pause == 0 for name, lims in made.items() if name != "shopify" for lim in lims)
