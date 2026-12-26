"""One request budget shared by every store on a platform that rate-limits by client IP (Shopify).

PoliteClient spaces requests per host, which is polite to each store but not to a platform: 1,100 Shopify
stores are one rate limiter to Shopify, and 32 workers each politely visiting a different store add up to a
burst it answers with 429s for everyone (run 2026-10-28: 14% of Shopify fetches ok). A PlatformLimiter
caps that platform's whole request rate and concurrency, and a block (429, or Shopify's 430 and 503) from
any of its stores pauses all of them (honoring Retry-After) and halves the rate until requests succeed again.

Per-host mode (POC, run 2026-10-30: 182 platform-wide pauses from 146 stores, timed out at 240 min): most 429s
are one store's own limit, so a block pauses only that store, and the platform pauses only on a 430 or when many
of the stores answering at once block (burst_hosts, burst_share, burst_window). A store asked to wait longer than
defer_after is parked (HostRateLimited) and ingest.run retries it after the main pass.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx

from .http import (
    BLOCK_STATUSES,
    MAX_STORE_WAIT,
    DeadlineReached,
    FetchError,
    asked_wait,
    is_challenge,
    store_wait,
)
from .http import retry_after_seconds as retry_after_seconds  # re-exported (tests, older callers)

log = logging.getLogger(__name__)

# 1.5 requests/s. 3/s (the 2026-10-26 run's pace, ~80 stores a minute) ran clean from 11-09 to 11-30, but on
# 2026-12-07, at the same 3/s, the same ~80 robots.txt a minute and about as many stores (1,113), Cloudflare in front
# of Shopify began answering 429 + `cf-mitigated: challenge` 10 minutes in (~1,800 requests) and kept challenging
# our IP for ~10 minutes: 114 stores refused on robots.txt. Half the pace sends ~900 requests in any 10 minutes.
# A precaution, not a measured threshold: Shopify staff tie challenges to shared-IP reputation, not request rate
# (docs/ingestion/DESIGN.md), and the 12-07 run was no faster than the clean ones; CHALLENGE_PAUSE is what answers
# that run's shape.
# ~1,200 stores x ~2.2 requests (robots.txt, ~1.2 pages) is ~2,600 requests: about 29 minutes, far inside the
# 225-minute window. Every redirect hop uses the same platform budget, alongside per-host spacing.
SHOPIFY_RPS = 1.5
SHOPIFY_CONCURRENCY = 8
# Squarespace publishes no limit for public pages or ?format=json, but answers a burst from one IP with 429s (HTML,
# no Retry-After) across all its sites: run 2026-11-02, its own 32-worker job sent ~1,040 requests in the first
# minute (~17/s) from one IP and drew 826 429s from ~175 sites (965 with the resume's own burst). The runs that drew
# none were slower: 2026-10-30 peaked at 1.5 requests/s (0 429s), and 2026-10-26 and 10-28 (no 429 errors) at ~36
# stores a minute, ~2.8 requests/s at the ~4.6 requests a store measured since. 2/s sits under every clean peak, and
# ~340 stores x ~4.6 requests is ~1,600 requests: about 13 minutes, far inside the 225-minute window. The same
# limiter as Shopify's (8 requests at once, paused and slowed by 429s).
SQUARESPACE_RPS = 2.0
# Shopify storefronts the generic crawl reads (probe platform `shopify?`, or a Shopify sitemap index:
# adapters.generic): one budget for all of them, on the generic job's IP, apart from the Shopify job's own (another
# IP). Run 2026-11-16: 23 of them newly answered Cloudflare's challenge (`cf-mitigated: challenge`, 429/403) on the
# dedicated IP while their pages were read with only per-host spacing, many stores at once. Each is now read from
# /products.json (one request per 250 products) at 1 request/s across all of them, 4 at once: stricter than Shopify's
# own job (SHOPIFY_RPS, 8 at once), and far below the ~20 stores x tens of pages a minute before. About 30 stores x
# ~3 requests is ~90 requests: under two minutes.
SHOPIFY_HOSTED = "shopify_hosted"
SHOPIFY_HOSTED_RPS = 1.0
SHOPIFY_HOSTED_CONCURRENCY = 4
# Shopify's edge (Cloudflare, in front of every Shopify store) challenging one of its stores is that edge refusing
# our IP, not one store's limit (run 2026-12-07: it challenged every Shopify store we asked for ~10 minutes, 09:33:25
# to 09:43:13, while the limiter kept starting ~10 new stores a minute into it, each one refused). So on the Shopify
# limiter the first challenge stops every request for CHALLENGE_PAUSE and halves its pace for the rest of the run;
# the challenged store itself is still a refusal, never asked again in the pass. Every pass of a run pauses so: the
# main crawl, its resume slot and crawl-retry (which may ask a store challenged earlier in the week again). Shopify
# only (connectors.Connector.challenge_pause, CHALLENGE_PAUSES): nothing shows Squarespace's sites share one
# challenging edge, so its limiter and the screen's keep treating a challenge as before. Below give_up_after (900 s);
# the pause also restarts the give-up clock, so it never makes the limiter give up and fail the waiting stores.
CHALLENGE_PAUSE = 840.0
# The platforms whose limiter pauses on a challenge (ingest.run's default; each Connector's challenge_pause). The
# Shopify-hosted stores the generic job reads from /products.json (SHOPIFY_HOSTED) sit behind the same Shopify edge,
# from the generic job's IP: their limiter pauses the same way in every job (ingest.run adds it to a connector's own).
CHALLENGE_PAUSES = {"shopify": CHALLENGE_PAUSE, SHOPIFY_HOSTED: CHALLENGE_PAUSE}


class RateLimited(FetchError):
    """The platform kept blocking for longer than the limiter waits: fail fast, retry in a later pass."""


class HostRateLimited(RateLimited):
    """One store asked us to wait (429/503 + Retry-After) longer than defer_after: the store is parked and
    retried after the main pass (ingest.run), while the platform's other stores carry on. wait: at most
    http.MAX_STORE_WAIT."""

    def __init__(self, message: str, host: str, wait: float) -> None:
        super().__init__(message)
        self.host = host
        self.wait = wait


def _host(response: httpx.Response) -> str:
    try:
        return response.request.url.host
    except RuntimeError:  # a response built without a request (tests)
        return "?"


class PlatformLimiter:
    def __init__(
        self,
        name: str,
        rate: float,
        max_concurrent: int,
        default_cooldown: float = 20.0,  # a 429 without Retry-After
        max_cooldown: float = 120.0,
        max_slowdown: float = 8.0,  # after 429s the rate drops to as little as rate / max_slowdown
        give_up_after: float = 900.0,  # only blocks for this long (Retry-After can understate a block): stop
        probe_every: float = 60.0,  # once stopped, let one request through this often to see if it lifted
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        # Per-host mode: a block pauses only the store that sent it (for its Retry-After); the whole platform
        # pauses and slows only when, within burst_window, at least burst_hosts distinct stores blocked and they
        # are at least burst_share of the stores that answered, or on a 430 (Shopify's IP-wide block). A store
        # whose pause is longer than defer_after raises HostRateLimited (when defer is on) instead of holding a
        # worker.
        per_host: bool = False,
        burst_hosts: int = 5,
        burst_share: float = 0.5,
        burst_window: float = 30.0,
        defer_after: float = 10.0,
        challenge_pause: float = 0.0,  # off unless the platform's edge is shared (CHALLENGE_PAUSES)
    ):
        if rate <= 0 or max_concurrent < 1:
            raise ValueError("rate must be > 0 and max_concurrent >= 1")
        self.name = name
        self.base_interval = 1.0 / rate
        self.interval = self.base_interval
        self.default_cooldown = default_cooldown
        self.max_cooldown = max_cooldown
        self.max_interval = self.base_interval * max_slowdown
        self.give_up_after = give_up_after
        self.probe_every = probe_every
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._sem = threading.BoundedSemaphore(max_concurrent)
        self._next = 0.0  # earliest start of the next request
        self.cooldown_until = 0.0
        # Bumped when cooldown_until moves: a waiter's reservation from before is void.
        self._cooldowns_set = 0
        self._blocked_since: float | None = None  # first block since the last success
        self._probe_at: float | None = None  # once given up: when the next probe request may go
        self.per_host = per_host
        self.burst_hosts = burst_hosts
        self.burst_window = burst_window
        self.burst_share = burst_share
        self._answered: dict[str, float] = {}  # host -> when it last answered without a block
        self.defer_after = defer_after
        # ingest's deferred rounds turn this off: wait out a store's pause instead of parking it. Those rounds
        # retry only stores already known to block, so their 429s say nothing about the platform: they never
        # count towards a platform-wide pause (live test 2026-10-31: 6 false pauses, down to 0.25 req/s).
        self.defer = True
        # A retry pass (crawl-retry, weekly's --retry-failed) asks again only stores that already failed, mostly on
        # blocks: their 429s say nothing about the platform either (A's real crawl 2026-10-31: all 5 platform pauses
        # came from that pass, down to 0.38 req/s). ingest.run turns this off for it.
        self.count_bursts = True
        # Stores that have blocked before in this run: a later block from one (the next page after a wait, a parked
        # store's retry) is that store's own limit again, and never counts towards a platform-wide pause. Only a
        # store's first block in a run counts; a 430 still pauses the platform. ingest.run adds the stores that
        # blocked in an earlier job of the same run (a resume, crawl-retry).
        self.ever_blocked: set[str] = set()
        # Stores ingest.run is backing off on a blocked page: their retries' blocks are expected, so (like a deferred
        # round's) they pause only that store and never count towards a platform-wide pause.
        self.quiet_hosts: set[str] = set()
        self.host_until: dict[str, float] = {}
        self._blocked: dict[str, float] = {}  # host -> when it last blocked, for burst detection
        self.challenge_pause = challenge_pause
        self._challenge_until = 0.0  # the current challenge pause's end
        # challenges: responses that were an edge's challenge; challenge_pauses: the pauses they started
        self.stats = {
            "requests": 0,
            "rate_limited": 0,
            "cooldowns": 0,
            "challenges": 0,
            "challenge_pauses": 0,
        }
        if per_host:
            self.stats |= {"host_pauses": 0, "deferred": 0}

    def _check_blocked(self, now: float) -> bool:
        """Past give_up_after, fail fast, except for one probe request every probe_every (half-open). True when
        this caller is the probe: it is claimed here, under the lock, so callers that come while it waits out a
        cooldown fail fast instead of each holding a slot through the cooldown and failing after it."""
        if self._blocked_since is None or now - self._blocked_since < self.give_up_after:
            return False
        if self._probe_at is None:
            self._probe_at = now + self.probe_every
        if now < self._probe_at:
            raise RateLimited(f"{self.name}: only blocks for {now - self._blocked_since:.0f}s, giving up")
        self._probe_at = now + self.probe_every
        return True

    def _wait_for_slot(self, until: float | None = None) -> None:
        """Sleep until this caller may start a request: past any cooldown and one interval after the last. until:
        the run's deadline on this limiter's clock (slot); a start past it isn't waited for: DeadlineReached at
        once, as a Crawl-delay past it (PoliteClient._wait_turn), so a pause (a challenge's 840 s) never holds a
        worker past the deadline."""
        probe = False
        while True:
            with self._lock:
                now = self._clock()
                probe = probe or self._check_blocked(now)
                start = max(now, self._next, self.cooldown_until)
                if until is not None and start > until:
                    raise DeadlineReached(f"the run's deadline passes before {self.name}'s pause ends")
                if (
                    probe
                ):  # the next probe is due probe_every after this one is sent, not after it was claimed
                    self._probe_at = start + self.probe_every
                if start <= now:
                    self._next = now + self.interval
                    self.stats["requests"] += 1
                    return
                self._next = start + self.interval  # reserve; re-checked on waking (a cooldown may begin)
                cooldowns_set = self._cooldowns_set
            self._sleep(start - now)
            with self._lock:
                now = self._clock()
                if self._cooldowns_set == cooldowns_set:  # no cooldown began, so the reservation stands
                    if not probe:
                        self._check_blocked(now)
                    self.stats["requests"] += 1
                    return

    def _wait_for_host(self, host: str | None, patient: bool = False) -> None:
        """Per-host mode: wait out this store's own pause, or park the store (HostRateLimited, so ingest.run retries
        it once the pause has passed): with defer on, a pause over defer_after; with it off (the deferred rounds), one
        over max_cooldown, which no worker is held for. patient: the store's last try in the run (ingest.run's final
        round), which no later round will retry: its pause is waited out, at most http.MAX_STORE_WAIT (a store's
        pause is never longer), so a fallback on the same host (squarespace's shop paths after a blocked sitemap)
        is read instead of failing on the pause the sitemap set."""
        if not self.per_host or host is None:
            return
        limit = MAX_STORE_WAIT if patient else self.defer_after if self.defer else self.max_cooldown
        while True:
            with self._lock:
                wait = self.host_until.get(host, 0.0) - self._clock()
                if wait <= 0:
                    return
                if wait > limit:
                    self.stats["deferred"] += 1
                    raise HostRateLimited(f"{host} asked to wait {wait:.0f}s; deferred", host, wait)
            self._sleep(wait)

    @contextmanager
    def slot(
        self, host: str | None = None, patient: bool = False, within: float | None = None
    ) -> Iterator[None]:
        """Hold one of the platform's request slots for the duration of one request. patient: _wait_for_host.
        within: seconds left before the run's deadline (PoliteClient.deadline), made absolute here, before any
        wait: time spent on a store's pause or queued for a slot never moves the deadline later."""
        until = None if within is None else self._clock() + within
        self._wait_for_host(host, patient)  # before taking a slot: a paused store never holds one
        # The slot first, then the time: callers queued for a slot can't bank rate-spacing time and then all
        # start at once when slots free up together.
        self._sem.acquire()
        try:
            self._wait_for_slot(until)
        except BaseException:
            self._sem.release()
            raise
        try:
            yield
        finally:
            self._sem.release()

    def record(self, response: httpx.Response) -> None:
        """Learn from a response: a block pauses the whole platform and slows it; a 2xx or 404 speeds it up;
        any other status (a 403, a 500) says nothing about the platform's limit. An edge's challenge, on any status
        (http.is_challenge: Cloudflare's 429 or 403 with `cf-mitigated: challenge`, SiteGround's 202), is no answer
        from the store, so neither a success nor an answer towards a burst's share: it pauses the whole platform
        (_challenged) where the limiter pauses on one (challenge_pause, Shopify's only); elsewhere a block-status
        challenge is a block like any other."""
        status = response.status_code
        if is_challenge(response):
            if self.challenge_pause > 0:
                self._challenged(response)
                return
            with self._lock:
                self.stats["challenges"] += 1
            if status not in BLOCK_STATUSES:
                return
        with self._lock:
            now = self._clock()
            if self.per_host and status not in BLOCK_STATUSES:
                self._answered[_host(response)] = now
            if 200 <= status < 300 or status in (404, 410):
                self._blocked_since = None
                self._probe_at = None
                self.interval = max(self.base_interval, self.interval * 0.97)
                return
            if status not in BLOCK_STATUSES:
                return
            self.stats["rate_limited"] += 1
            asked = asked_wait(response)
            wait = min(self.max_cooldown, self.default_cooldown if asked is None else asked)
            if self.per_host and status != 430:
                host = _host(response)
                # the store's own pause is as long as it asked, up to http.MAX_STORE_WAIT (5 minutes: a store asking
                # for longer is asked again then, in ingest.run's next deferred round); the platform's is capped lower
                pause = wait if asked is None else store_wait(asked)
                self.host_until[host] = max(self.host_until.get(host, 0.0), now + pause)
                known = host in self.ever_blocked
                self.ever_blocked.add(host)
                if not self.defer or not self.count_bursts or known or host in self.quiet_hosts:
                    # A deferred round, a retry pass, a page backoff, or a store that blocked before: its own
                    # pause only.
                    self.stats["host_pauses"] += 1
                    return
                self._blocked[host] = now
                cut = now - self.burst_window
                for d in (self._blocked, self._answered):
                    for h in [h for h, t in d.items() if t < cut]:
                        del d[h]
                blocked = len(self._blocked)
                answered = len(self._answered.keys() - self._blocked.keys())
                if blocked < self.burst_hosts or blocked < self.burst_share * (blocked + answered):
                    self.stats["host_pauses"] += 1
                    log.info("%s: %d from %s; pausing that store %.0fs", self.name, status, host, wait)
                    return
                log.warning(
                    "%s: %d of %d stores blocked within %.0fs: platform-wide",
                    self.name,
                    blocked,
                    blocked + answered,
                    self.burst_window,
                )
                self._blocked.clear()
            if self._blocked_since is None:
                self._blocked_since = now
            if now + wait > self.cooldown_until:
                if now >= self.cooldown_until:  # a new block, not another request that was in flight with it
                    self.interval = min(self.max_interval, self.interval * 2)
                    self.stats["cooldowns"] += 1
                    log.warning(
                        "%s: %d from %s; pausing all %s requests %.0fs, then %.2f requests/s",
                        self.name,
                        status,
                        _host(response),
                        self.name,
                        wait,
                        1 / self.interval,
                    )
                self.cooldown_until = now + wait
                self._next = self.cooldown_until  # reservations made before the cooldown are void
                self._cooldowns_set += 1

    def _challenged(self, response: httpx.Response) -> None:
        """An edge's challenge (CHALLENGE_PAUSE): every store waits challenge_pause and the platform's pace halves
        for the rest of the run (at most down to rate / max_slowdown), in every pass (a retry pass's and a deferred
        round's challenges too: unlike their 429s, a challenge is the edge's answer to our IP). Challenges that come
        while that pause is on (the requests in flight with the first) are the same one. The pause restarts the
        give-up clock at its end: it is our own silence, not time spent being blocked. It adds to challenge_pauses,
        never to cooldowns."""
        with self._lock:
            now = self._clock()
            self.stats["challenges"] += 1
            if response.status_code in BLOCK_STATUSES:
                self.stats["rate_limited"] += 1
            if now < self._challenge_until:
                return
            self.stats["challenge_pauses"] += 1
            self._challenge_until = now + self.challenge_pause
            # Our own silence is not time spent being blocked: a block before the challenge (a 430, a burst) with no
            # success since gives up give_up_after past the pause's end, not during or right after it.
            if self._blocked_since is not None:
                self._blocked_since = self._challenge_until
            self._probe_at = None
            self.base_interval = min(self.max_interval, self.base_interval * 2)
            self.interval = max(self.interval, self.base_interval)
            if self._challenge_until > self.cooldown_until:
                self.cooldown_until = self._challenge_until
                self._next = self.cooldown_until  # reservations made before the pause are void
                self._cooldowns_set += 1
            log.warning(
                "%s: %d challenge from %s; pausing all %s requests %.0fs, then at most %.2f requests/s",
                self.name,
                response.status_code,
                _host(response),
                self.name,
                self.challenge_pause,
                1 / self.base_interval,
            )
