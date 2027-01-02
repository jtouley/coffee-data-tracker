"""One host's trouble stays its own while many are asked at once (discover.probe's `paced`, #407). Synthetic hosts
under .test, answered by respx on a fake clock: no site is asked."""

import functools
import threading

import httpx
import pytest
import respx

from coffeedata import discover, http
from coffeedata.ratelimit import PlatformLimiter
from tests.test_ratelimit import FakeTime

HOSTS = [f"s{i}.test" for i in range(8)]


@pytest.fixture
def clock(monkeypatch) -> FakeTime:
    """The client's spacing and the paced limiter on one fake clock, which their waits advance."""
    clock = FakeTime()
    monkeypatch.setattr(http, "time", clock)
    limiter = functools.partial(PlatformLimiter, clock=clock.monotonic, sleep=clock.sleep)
    monkeypatch.setattr(discover, "PlatformLimiter", limiter)
    return clock


def _probe(answer, hosts: list[str], workers: int = 1) -> dict[str, str]:
    """A paced probe of `hosts`: each one's status. `answer` gives a request's response; None is an ordinary shop's."""

    def reply(request: httpx.Request) -> httpx.Response:
        if (got := answer(request)) is not None:
            return got
        return httpx.Response(200, text="<html>") if request.url.path == "/" else httpx.Response(404)

    with respx.mock as m:
        m.route().mock(side_effect=reply)
        return {r["roaster_id"]: r["status"] for r in discover.probe(hosts, workers=workers, paced=True)}


def test_a_throttled_host_delays_only_itself(clock):
    asked: list[tuple[float, str]] = []

    def answer(request):
        asked.append((clock.t - 1000, request.url.host))
        if request.url.host == HOSTS[0] and request.url.path == "/":
            return httpx.Response(429, headers={"retry-after": "120"})
        return None

    got = _probe(answer, HOSTS)
    assert got == {HOSTS[0]: "http_429"} | dict.fromkeys(HOSTS[1:], "ok")
    assert [h for _, h in asked].count(HOSTS[0]) == 2  # robots.txt and the refusal: no retry, no www
    # four requests a shop at no more than a second each: nobody waited out the 120 s
    assert max(at for at, _ in asked) <= 4 * len(HOSTS)


def test_a_host_that_has_not_answered_holds_up_only_itself(clock):
    others_done = threading.Event()
    finished: set[str] = set()
    released: list[bool] = []

    def answer(request):
        host = request.url.host
        if host == HOSTS[0] and not released:
            released.append(others_done.wait(5))  # False: the others waited behind this one
        elif request.url.path.startswith("/wp-json"):  # the probe's last request of a shop
            finished.add(host)
            if finished >= set(HOSTS[1:]):
                others_done.set()
        return None

    got = _probe(answer, HOSTS, workers=2)
    assert released == [True]
    assert got == dict.fromkeys(HOSTS, "ok")


@pytest.mark.parametrize(
    ("path", "refusal", "status"),
    [
        ("/robots.txt", httpx.Response(429), "http_429"),
        ("/", httpx.Response(429), "http_429"),
        ("/", httpx.Response(403, headers={"cf-mitigated": "challenge"}), "blocked"),
    ],
    ids=["429 on robots.txt", "429 on the home page", "challenge on the home page"],
)
def test_hosts_refusing_in_a_row_stop_the_requests(clock, path, refusal, status):
    asked: list[str] = []

    def answer(request):
        asked.append(request.url.host)
        return refusal if request.url.path == path else None

    got = _probe(answer, HOSTS)
    refused = HOSTS[: discover.REFUSED_IN_A_ROW]
    assert got == dict.fromkeys(refused, status)
    each = 1 if path == "/robots.txt" else 2  # up to the refusal, once
    assert asked == [h for h in refused for _ in range(each)]
