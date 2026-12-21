"""Shared test helpers, moved unchanged from test_ratelimit.py so other test modules don't import a test module."""

import httpx

from coffeedata import ingest
from coffeedata.ratelimit import PlatformLimiter


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, d: float) -> None:
        self.sleeps.append(round(d, 6))
        self.t += d


def _page(ids):
    return httpx.Response(
        200, json={"products": [{"id": i, "title": f"P{i}", "handle": f"p{i}", "variants": []} for i in ids]}
    )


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
