"""A polite HTTP client: identifies itself, honors robots.txt, spaces requests per host, retries."""

from __future__ import annotations

import contextlib
import copy
import email.utils
import hashlib
import logging
import math
import os
import posixpath
import random
import re
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urljoin, urlparse, urlsplit

import httpx

from .netguard import (
    MAX_REQUEST_S,
    OffSiteRedirect,
    RefusedAddress,
    RequestTooSlow,
    guarded_transport,
    ip_literal,
    on_site,
    ran_out_connecting,
    remaining,
    request_deadline,
    too_slow,
)
from .text import scrub_surrogates

if TYPE_CHECKING:
    from .ratelimit import PlatformLimiter

log = logging.getLogger(__name__)

USER_AGENT = "RegistryCoffeeBot/1.0 (+https://registry.coffee/bot; support@registry.coffee)"
# Our robots.txt product tokens (RFC 9309): the current one, and the one we crawled under before (`coffee-data`), so a
# store's rules for either keep applying. A group applies when its user-agent line names one of them, matched
# case-insensitively as a whole token (never as a substring); only when no group names us does the `*` group apply.
ROBOTS_TOKENS = ("RegistryCoffeeBot", "coffee-data")
# The longest robots.txt Crawl-delay we wait between requests to one host (60 s), so a catalog still finishes within
# the crawl window. A longer one is capped here, and the cap is recorded (fetches.crawl_delays); a store that wants
# slower crawling can email us. Separate from the cap on one-off waits a store asks for (Retry-After).
MAX_CRAWL_DELAY = 60.0
# "Slow down": 429, Shopify's 430 (an IP-wide security block), and a 503 that can mean the same.
BLOCK_STATUSES = (429, 430, 503)
RETRY_STATUSES = (429, 430, 500, 502, 503, 504)
# A server error the client retries; one asking for longer than MAX_RETRY_WAIT is a pause like a block (server_pause).
SERVER_RETRY_STATUSES = tuple(s for s in RETRY_STATUSES if s not in BLOCK_STATUSES)
# A robots.txt that didn't answer is remembered this long, so the host's fetches fail fast instead of each asking
# again. A site whose robots.txt always answers 5xx is never crawled: by design (RFC 9309 allows a 5xx to mean
# "disallow everything", and Google treats it so); we never fetch without a store's rules.
ROBOTS_RETRY_AFTER = 900.0
# A robots.txt that answered a block (429, 430, 503) is a pause, not a non-answer: it is remembered for its
# Retry-After, else this long, and the store is deferred (ingest.run), not given up on.
ROBOTS_BLOCK_RETRY_AFTER = 60.0
# The longest the client waits between its own tries of one URL. A Retry-After longer than this isn't cut short: the
# client stops trying, and the store is deferred until it has passed (ingest.run).
MAX_RETRY_WAIT = 30.0
# The owner's rule: we wait at most 5 minutes for anything a store asks for. A Retry-After (on the catalog or on
# robots.txt, as seconds or as an HTTP date), the limiter's pause for one store (ratelimit.HostRateLimited) and a
# Shopify page's backoff are all cut to this. A store asking for longer is asked again after 300 s, in the next
# deferred round (ingest.run): never given up on just for asking, and never allowed to hold a job past its window.
# A store that wants longer can tell us why; we'll wait 5 minutes.
MAX_STORE_WAIT = 300.0
MAX_REDIRECTS = 20
# The most body one response may bring into memory, decompressed (COFFEEDATA_MAX_RESPONSE_MB, default 32 MiB). A
# catalog page or a product page is far below it; a video or a runaway page at a product URL is not, and fails that
# roaster's fetch (ResponseTooLarge) instead of the job's memory (crawl-generic's OOM kill, 2026-11-02). Sitemaps get
# their own, higher cap (sitemap.SITEMAP_MAX_BYTES, through with_max_response): the protocol allows 50 MB.
MAX_RESPONSE_BYTES = int(float(os.environ.get("COFFEEDATA_MAX_RESPONSE_MB") or 32) * 2**20)


# An edge's challenge in place of the page: SiteGround's anti-bot answers HTTP 202 with `sg-captcha: challenge` (and
# a body that sends a browser to /.well-known/sgcaptcha/), from the first request on and to every retry (run
# 2026-11-02: 38 stores, all on SiteGround, challenged from Cloud Run's shared egress). A refusal, not a pause: never
# retried, never deferred within the run, never read as content, and never as a store's robots.txt.
CHALLENGE_STATUSES = (202,)
# Headers an edge sets only on a challenge (any value). Cloudflare's is `cf-mitigated: challenge` (is_challenge).
CHALLENGE_HEADERS = ("sg-captcha",)
# A refusal or block. Each one is recorded with the headers Shopify Support asks for (and that tell a Cloudflare
# challenge, `cf-mitigated: challenge` with an HTML body, or SiteGround's, `sg-captcha`, from a rate limit), plus
# the egress IP it was sent from.
LOGGED_BLOCK_STATUSES = (*CHALLENGE_STATUSES, 403, 429, 430, 503)
BLOCK_HEADERS = (
    "server",
    "cf-mitigated",
    "content-type",
    "retry-after",
    "cf-ray",
    "x-request-id",
    "sg-captcha",
)
MAX_BLOCKS_PER_FETCH = 20  # a store that refuses every try doesn't fill its fetch row with copies
# A request that got no HTTP response at all (fetches.transport_errors): the first 20 per fetch, each with the phase it
# failed in (transport_phase) and the egress IP, so a run's data says why (run 2026-11-16: 36 generic stores whose
# robots.txt got no response were recorded only as "RobotsUnavailable <url>").
MAX_TRANSPORT_ERRORS_PER_FETCH = 20
TRANSPORT_DETAIL_CHARS = 200
# RFC 9309 2.4: "If a crawler cannot fetch robots.txt due to the server being unreachable, a crawler MAY use a cached
# copy ... for up to 24 hours or longer". The owner's rule (2026-11-18): when robots.txt is unreachable (no response,
# or a 5xx that isn't a pause), the newest robots.txt we stored for that host (fetches.robots, probes.robots, source
# `live`) is used if it is at most this old, and its rules are followed exactly; older or none, nothing is fetched,
# as before. A challenge, a 401/403 and a pause (429, 430, 503, a 5xx with a long Retry-After) never use a copy.
ROBOTS_COPY_MAX_AGE_S = 30 * 86400.0
# RFC 9309 2.5: crawlers MUST parse at least 500 KiB. The live rules are always parsed from the whole file; only the
# body we store is cut, at its last complete line within this many bytes (http.stored_body).
ROBOTS_BODY_MAX_BYTES = 500 * 1024
EGRESS_TTL = 60.0  # seconds an egress-IP lookup is reused (default egress can change IP between connections)
_egress_lock = threading.Lock()
_egress: dict[str, Any] = {"ip": None, "at": None}


def egress_ip() -> str | None:
    """The public IP this process's requests leave from, as best known: COFFEEDATA_EGRESS_IP if the job sets it
    (a dedicated NAT IP is known in advance), else a lookup at COFFEEDATA_EGRESS_ECHO_URL (a plain-text "what is
    my IP" endpoint, not a store), reused for EGRESS_TTL; None when neither is configured or the lookup fails."""
    if fixed := os.environ.get("COFFEEDATA_EGRESS_IP"):
        return fixed
    url = os.environ.get("COFFEEDATA_EGRESS_ECHO_URL")
    if not url:
        return None
    with _egress_lock:
        if _egress["at"] is not None and time.monotonic() - _egress["at"] < EGRESS_TTL:
            return _egress["ip"]
        try:
            r = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=5.0)
            text = r.text.strip()
            ip = text if r.status_code == 200 and 0 < len(text) <= 45 and " " not in text else None
        except httpx.HTTPError:
            ip = None
        _egress.update(ip=ip, at=time.monotonic())
        return ip


def retry_after_seconds(value: str | None, now: datetime | None = None) -> float | None:
    """Retry-After as seconds: delta-seconds or an HTTP date. None if missing or unreadable."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


def asked_wait(r: httpx.Response) -> float | None:
    """How long a response asked us to wait, in seconds: its Retry-After, else the WooCommerce Store API's own
    `RateLimit-Retry-After` (sent with its 429s when the store turns rate limiting on: docs/apis/store-api/
    rate-limiting.md; Authentication.php). None if it said neither. Callers cap it (store_wait, MAX_RETRY_WAIT)."""
    asked = retry_after_seconds(r.headers.get("retry-after"))
    return asked if asked is not None else retry_after_seconds(r.headers.get("ratelimit-retry-after"))


def jittered(seconds: float) -> float:
    """A backoff with up to 25% added at random, so stores (and workers) that failed together don't retry together.
    Only ever longer: a wait a store asked for is never cut short."""
    return seconds * (1.0 + 0.25 * _random())


_random = random.random  # tests patch it


def store_wait(asked: float) -> float:
    """A wait a store asked for, as we honor it: at most MAX_STORE_WAIT."""
    return min(max(0.0, asked), MAX_STORE_WAIT)


def server_pause(r: httpx.Response) -> float | None:
    """A 500, 502 or 504 whose Retry-After is longer than MAX_RETRY_WAIT: a pause, like a block's. The client stops
    trying and the store is deferred past it (ingest.run, at most MAX_STORE_WAIT), never failed after one request.
    None for any other response (a shorter Retry-After is waited out by the client's own retries)."""
    if r.status_code not in SERVER_RETRY_STATUSES:
        return None
    asked = asked_wait(r)
    return store_wait(asked) if asked is not None and asked > MAX_RETRY_WAIT else None


def block_status(e: BaseException | None) -> int | None:
    """The block status (BLOCK_STATUSES) a failure carries, itself or in its causes: a FetchError's status, or the
    response of a wrapped HTTPStatusError. None for anything else."""
    for c in causes(e):
        if isinstance(c, FetchError) and c.status in BLOCK_STATUSES:
            return c.status
        if isinstance(c, httpx.HTTPStatusError) and c.response.status_code in BLOCK_STATUSES:
            return c.response.status_code
    return None


def causes(e: BaseException | None) -> Iterator[BaseException]:
    """e, then each __cause__ in turn, each once: a cycle (an exception that is its own cause, as some mocks make)
    ends the walk instead of hanging the worker."""
    seen: set[int] = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        yield e
        e = e.__cause__


def challenged(e: BaseException) -> bool:
    """An edge answered with a challenge (is_challenge: a 202, or SiteGround's `sg-captcha` or Cloudflare's
    `cf-mitigated: challenge` header on any status) instead of the catalog, a page, a price or its robots.txt."""
    return any(
        (isinstance(c, FetchError) and (c.challenge or c.status in CHALLENGE_STATUSES))
        or (isinstance(c, httpx.HTTPStatusError) and is_challenge(c.response))
        for c in causes(e)
    )


def challenge_error(r: httpx.Response, url: str) -> FetchError | None:
    """The FetchError for a response that is an edge's challenge (is_challenge), else None."""
    if not is_challenge(r):
        return None
    return FetchError(f"HTTP {r.status_code} (a challenge) {url}", status=r.status_code, challenge=True)


def is_challenge(r: httpx.Response) -> bool:
    """The response is an edge's challenge, not the page: a CHALLENGE_STATUSES answer, a SiteGround `sg-captcha`
    header, or Cloudflare's `cf-mitigated: challenge`, whatever the status."""
    h = r.headers
    return (
        r.status_code in CHALLENGE_STATUSES
        or any(k in h for k in CHALLENGE_HEADERS)
        or h.get("cf-mitigated", "").lower() == "challenge"
    )


def block_record(r: httpx.Response, robots: dict | None = None) -> dict:
    """What one refused or blocked response said about itself (raw.fetches.blocks). robots: the robots.txt copy the
    request was made under (PoliteClient.robots_used for its host): `live` or `cached`, and a cached copy's age."""
    h = r.headers
    return {"at": datetime.now(UTC).replace(microsecond=0), "status": r.status_code, "host": r.url.host,
            "path": r.url.path, **{k.replace("-", "_"): h.get(k) for k in BLOCK_HEADERS},
            "egress_ip": egress_ip(),
            "robots": (robots or {}).get("source"), "robots_age_s": (robots or {}).get("age_s")}  # fmt: skip


def _chain(e: BaseException) -> Iterator[BaseException]:
    """e and every exception behind it (__cause__ and __context__), each once: httpx raises its own error from
    httpcore's, which was raised while handling the socket's or ssl's."""
    seen: set[int] = set()
    todo: list[BaseException] = [e]
    while todo:
        c = todo.pop(0)
        if id(c) in seen:
            continue
        seen.add(id(c))
        yield c
        todo += [x for x in (c.__cause__, c.__context__) if x is not None]


_DNS_TEXT = ("name or service not known", "temporary failure in name resolution", "nodename nor servname",
             "getaddrinfo", "no address associated", "name resolution")  # fmt: skip


def transport_phase(e: BaseException) -> str:
    """Where a request that got no HTTP response failed: dns, connect_timeout, connection_refused, connection_reset,
    tls, local_address (no local address or port for the connection: EADDRNOTAVAIL, which netguard's last address
    tried can give, an IPv6 one from a container without IPv6, as well as a NAT out of ports), connect (another
    connect failure), read_timeout, write_timeout, pool_timeout (our own pool), read, write, protocol (the server
    broke HTTP), or other. Read from the exception and the ones behind it (_chain); the text of the message decides
    only when no exception type does."""
    import errno
    import socket
    import ssl

    chain = list(_chain(e))
    if any(isinstance(c, RefusedAddress) for c in chain):
        return "refused_address"  # netguard: an address the crawler never connects to
    if any(isinstance(c, OffSiteRedirect) for c in chain):
        return "off_site_redirect"
    if too_slow(e):
        return "total_timeout"  # netguard.MAX_REQUEST_S
    for kind, phase in (
        (httpx.ConnectTimeout, "connect_timeout"),
        (httpx.ReadTimeout, "read_timeout"),
        (httpx.WriteTimeout, "write_timeout"),
        (httpx.PoolTimeout, "pool_timeout"),
    ):
        if isinstance(e, kind):
            return phase
    for c in chain:
        if isinstance(c, socket.gaierror):
            return "dns"
        if isinstance(c, OSError) and c.errno == errno.EADDRNOTAVAIL:
            return "local_address"  # "Cannot assign requested address": not necessarily the NAT
        if isinstance(c, ssl.SSLError | ssl.CertificateError):
            return "tls"
        if isinstance(c, ConnectionRefusedError):
            return "connection_refused"
        if isinstance(c, ConnectionResetError | BrokenPipeError):
            return "connection_reset"
    text = " ".join(str(c) for c in chain).lower()
    if any(t in text for t in _DNS_TEXT):
        return "dns"
    if "ssl" in text or "tls" in text or "certificate" in text:
        return "tls"
    if "connection refused" in text or "errno 111" in text:
        return "connection_refused"
    if "reset by peer" in text or "errno 104" in text or "connection reset" in text:
        return "connection_reset"
    if "cannot assign requested address" in text or "errno 99" in text:
        return "local_address"
    for other, phase in (
        (httpx.ConnectError, "connect"),
        (httpx.ReadError, "read"),
        (httpx.WriteError, "write"),
        (httpx.RemoteProtocolError, "protocol"),
        (httpx.TimeoutException, "read_timeout"),
    ):
        if isinstance(e, other):
            return phase
    return "other"


def transport_record(url: str, e: BaseException, robots_request: bool) -> dict:
    """One request that got no HTTP response (raw.fetches.transport_errors)."""
    u = urlparse(url)
    inner = [c for c in _chain(e) if c is not e]
    return {
        "at": datetime.now(UTC).replace(microsecond=0),
        "host": u.hostname,
        "path": u.path,
        "robots_txt": robots_request,
        "phase": transport_phase(e),
        "error_class": type(e).__name__,
        # the innermost cause's class (an OSError, ssl's error), which the phase was read from
        "cause_class": type(inner[-1]).__name__ if inner else None,
        "detail": str(e)[:TRANSPORT_DETAIL_CHARS] or None,
        "egress_ip": egress_ip(),
    }


def failure_kind(e: BaseException) -> str | None:
    """Why a fetch failed, as one short token for fetches.error (ingest.stored_error writes it as `[kind] ` in front),
    the first that fits: robots.txt's own kind (RobotsUnavailable.kind) when robots.txt didn't answer; deadline (the
    run's deadline stopped it: DeadlineReached); too_large (a body over the cap, whatever its status: checked before
    the status, as on robots.txt); challenge_<status> (an edge's challenge); block_<status> (429, 430, 503);
    disallowed (robots.txt disallows the URL: Blocked); a transport phase (transport_phase: dns, connection_refused,
    connection_reset, tls, connect_timeout, read_timeout, local_address...); or http_<status> (any other non-200).
    None when the chain says none of these (abstain: no prefix, and the message still says what happened). A
    diagnostic for people reading fetches, never read by the crawler. Its words differ from importers.FETCH_KINDS on
    purpose: the transport phases are finer than the importers' connect/timeout/network."""
    chain = list(causes(e))
    for c in chain:
        if isinstance(c, RobotsUnavailable) and c.kind:
            return c.kind
    if any(isinstance(c, DeadlineReached) for c in chain):
        return "deadline"
    if any(isinstance(c, ResponseTooLarge) for c in chain):
        return "too_large"
    if challenged(e):
        code = next((s for c in chain if (s := _status_of(c)) is not None), None)
        return f"challenge_{code}" if code is not None else "challenge"
    if (code := block_status(e)) is not None:
        return f"block_{code}"
    if any(isinstance(c, Blocked) and not isinstance(c, ScheduleOnlyHost) for c in chain):
        return "disallowed"
    for c in chain:
        if isinstance(c, httpx.TransportError):
            phase = transport_phase(c)
            return None if phase == "other" else phase
    code = next((s for c in chain if (s := _status_of(c)) is not None), None)
    return f"http_{code}" if code is not None else None


def _status_of(e: BaseException) -> int | None:
    """The HTTP status one exception carries: a FetchError's own, or a wrapped HTTPStatusError's response's."""
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code
    return e.status if isinstance(e, FetchError) else None


def wrapped_message(e: BaseException, url: str) -> str:
    """The message of the FetchError a catalog call raises from an httpx error: its class and the URL, then the
    error's own message (robots.txt's reason, the socket's error), which the stored fetches.error keeps."""
    return f"{type(e).__name__} {url}" + (f": {e}" if str(e) else "")


class FetchError(Exception):
    """A catalog request failed (non-200, bad JSON, blocked). The roaster's fetch is recorded as an error. status:
    the HTTP status, when the failure was a non-200 answer (ingest.blocked reads it). challenge: the answer was an
    edge's challenge (is_challenge: a 202, or a challenge header on any status), read by challenged()."""

    def __init__(self, *args: object, status: int | None = None, challenge: bool = False) -> None:
        super().__init__(*args)
        self.status = status
        self.challenge = challenge


class ResponseTooLarge(FetchError):
    """A response body over the client's max_response_bytes (said by its content-length, or counted as it was read,
    decompressed). Not an httpx.HTTPError: it is never retried, and it fails the roaster's fetch. status: the
    response's HTTP status."""


class Blocked(FetchError):
    """robots.txt disallows the URL. robots_status: the HTTP status robots.txt answered with when that answer itself
    disallowed everything (401 or 403: RobotsRules.refused_with), else None; `status` stays None."""

    robots_status: int | None = None


class Unavailable(FetchError):
    """The store is closed, deactivated or password-protected: Shopify's "This store is unavailable" page, a redirect
    to /password, or a robots.txt that disallows the whole site. A fetch status of its own (`unavailable`), not an
    error or a block: retrying won't help, and it doesn't count against the run's ok rate."""


class SiteDisallowed(Unavailable, Blocked):
    """robots.txt disallows the whole site (/), not just the catalog path: the store is closed to us (Big Guns,
    deactivated, 2026-10-31). Still a Blocked, so callers that try another path on a block keep doing so."""


class ScheduleOnlyHost(Blocked):
    """A host only the scheduled importers workflow may fetch (SCHEDULE_ONLY_HOSTS), asked for by any other client."""


class OptedOutHost(Unavailable):
    """A host of a shop that opted out (PoliteClient(opted_out=...)): nothing is asked of it, robots.txt included.
    An Unavailable, since the store is closed to us and asking again won't change that: not an error, a refusal or a
    block, and never deferred. host: the refused host. redirect: the status of the redirect that pointed there, or None
    when it was the address asked for."""

    def __init__(self, host: str, redirect: int | None) -> None:
        super().__init__(("redirects to" if redirect else "is") + " a shop that opted out: not fetched")
        self.host = host
        self.redirect = redirect


# Hosts no client may fetch unless it was built for the scheduled importers job (PoliteClient(schedule_only_ok=True),
# cli.cmd_importer_snapshot): Royal Coffee, whose terms restrict automated access and AI tools (importers.py). Kept as
# SHA-256 of the bare host, so the address itself is written only in .github/workflows/importers.yml. A host covers
# its subdomains. The roaster registry, discovery and add-roaster refuse it too (registry.is_storefront_host, current).
SCHEDULE_ONLY_HOSTS_SHA256 = frozenset({"1c556bc56014079a0a09b5ee70a3382f52ef714ade7280acdb9f187c3ba736bb"})


def _schedule_only_name(name: str) -> bool:
    labels = name.strip(".").split(".")
    return any(
        hashlib.sha256(".".join(labels[i:]).encode()).hexdigest() in SCHEDULE_ONLY_HOSTS_SHA256
        for i in range(len(labels) - 1)
    )


def _host_spellings(h: str) -> set[str]:
    """Every host `h` (a host, domain or URL) can name: the host the HTTP library will connect to (httpx.URL, which
    maps other dot characters to "." and applies IDNA) and the host urlsplit reads, for the text as written and for
    its compatibility-normalized form (NFKC: full-width letters and dots). Where either can't read it, also its
    host-like parts, so a malformed value that contains the store is still refused."""
    names: set[str] = set()
    for text in dict.fromkeys((h, unicodedata.normalize("NFKC", h))):
        target = text if "//" in text else f"//{text}"
        failed = False
        try:
            names.add(httpx.URL(target).raw_host.decode("ascii", "replace"))
        except (httpx.InvalidURL, ValueError, TypeError, UnicodeError):
            failed = True
        try:
            names.add(urlsplit(target).hostname or "")
        except ValueError:
            failed = True
        if failed:
            names |= set(re.findall(r"[a-z0-9][a-z0-9.-]*", text.lower()))
    return {n.lower().strip(".") for n in names if n}


def schedule_only_host(host: str | None) -> bool:
    """Whether `host` (a host, domain or URL) is, or is under, one of SCHEDULE_ONLY_HOSTS_SHA256, in any spelling the
    HTTP library treats as that host (_host_spellings). Never raises: a malformed value ("[www.roaster.example](http",
    an unmatched bracket) is refused when any host-like part of it is the store, and is otherwise not the store."""
    h = (host or "").strip()
    return any(_schedule_only_name(name) for name in _host_spellings(h))


# What Shopify's closed or deactivated storefront page says (lowercased). Read only on a non-200, non-JSON answer
# to Shopify's catalog path (SHOPIFY_CATALOG_PATH): another platform's page with the same words (a Squarespace
# shop "currently unavailable until Monday") is not this signature, and neither is any 200 page.
SHOPIFY_CATALOG_PATH = "/products.json"
UNAVAILABLE_MARKERS = (
    "this store is unavailable",
    "store is currently unavailable",
    "this shop is unavailable",
    "shop is currently unavailable",
)


def unavailable_reason(r: httpx.Response) -> str | None:
    """Why this response says the store is closed, if it does: a redirect to a password page, or Shopify's
    closed-store page (a non-200 HTML answer to /products.json with its wording)."""
    if r.url.path.rstrip("/") == "/password" or any(h.url.path.rstrip("/") == "/password" for h in r.history):
        return f"password-protected: {r.url.host}"
    closed_page = (
        r.status_code != 200
        and "json" not in r.headers.get("content-type", "")
        and (r.history[0] if r.history else r).request.url.path.rstrip("/") == SHOPIFY_CATALOG_PATH
    )
    if closed_page:
        text = r.text[:20_000].lower() if r.content else ""
        if any(m in text for m in UNAVAILABLE_MARKERS):
            return f"store unavailable (HTTP {r.status_code}): {r.url.host}"
    return None


class RobotsUnavailable(FetchError, httpx.HTTPError):
    """robots.txt didn't answer with the store's rules (429, 430, 5xx, an edge's challenge, a 1xx, a 3xx without a
    location, or a network error) after the client's retries, so nothing on that host is fetched for
    ROBOTS_RETRY_AFTER (a block, or a 5xx's long Retry-After (server_pause): for its Retry-After, at most
    MAX_STORE_WAIT, else ROBOTS_BLOCK_RETRY_AFTER). Callers treat it like a network error: this fetch fails and a
    later one asks again. status: a block's or a paused 5xx's status (ingest defers the store, after wait seconds)
    or a challenge's.
    unreachable: the host itself couldn't be reached (DNS, refused connection), not just robots.txt. challenge:
    robots.txt was answered with an edge's challenge (is_challenge: a 202, or a challenge header on any status),
    which ingest counts as a refusal and never defers. http_status: the HTTP status robots.txt answered with,
    whatever it was (None: no answer), for a caller that reports it without the message, which names the host
    (importers.fetch_failed); `status` keeps its narrower meaning above. kind: why, as failure_kind's token
    (a transport phase, challenge_<status>, block_<status>, http_<status>, too_large), kept with the host's remembered
    failure so a later fetch that fails fast on it says the same; recorded only, never decides anything."""

    def __init__(
        self,
        message: str,
        unreachable: bool = False,
        status: int | None = None,
        challenge: bool = False,
        wait: float | None = None,
        http_status: int | None = None,
        kind: str | None = None,
    ) -> None:
        super().__init__(message, status=status, challenge=challenge)
        self.unreachable = unreachable
        self.wait = wait
        self.http_status = http_status
        self.kind = kind


class DeadlineReached(FetchError):
    """The run's deadline (PoliteClient.deadline) passed before this request was sent, or would pass
    before a host's Crawl-delay turn: the fetch stops where it is, without sleeping out the delay.
    An adapter turns it into models.PartialCatalog with the products it read whole, stored as a `partial` fetch."""


class PartialCatalog(Exception):
    """A fetch that read only part of the catalog (the run's deadline: DeadlineReached; a WooCommerce count that
    differs from X-WP-Total; a sitemap that couldn't be read whole): `items` are the products it read whole. ingest
    stores them as an ok fetch marked `partial`, with this message as its fetches.error, so dbt keeps the products
    it didn't read listed instead of reading them as delisted; with no items it is the fetch's error. page: where a
    paged catalog stopped (Shopify), so a resume continues from that page (ingest.run parks it) instead of page 1."""

    def __init__(self, message: str, items: list, page: int | None = None) -> None:
        super().__init__(message)
        self.items = items
        self.page = page


class NotCatalog(FetchError):
    """HTTP 200, but the body isn't the JSON a catalog endpoint returns (e.g. an HTML or challenge page)."""


@dataclass
class _RobotsGroup:
    agents: list[str] = field(default_factory=list)
    # its allow and disallow lines, as written: ("allow" | "disallow", path pattern)
    rules: list[tuple[str, str]] = field(default_factory=list)
    delays: list[str] = field(default_factory=list)  # its Crawl-delay values, as written


def _robots_groups(lines: Iterable[str]) -> list[_RobotsGroup]:
    """robots.txt's groups (RFC 9309 2.2): consecutive user-agent lines start a group, and a user-agent line after a
    rule line starts the next one. Other lines (Sitemap, unknown keys) don't end a group. Lines before the first
    user-agent line are no group's."""
    groups: list[_RobotsGroup] = []
    group, in_rules = None, False
    for n, raw in enumerate(lines):
        # a UTF-8 byte-order mark before the first line would hide its key (`\ufeffUser-agent`), and so its group
        line = (raw.lstrip("\ufeff") if n == 0 else raw).split("#", 1)[0].strip()
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if group is None or in_rules:
                group, in_rules = _RobotsGroup(), False
                groups.append(group)
            group.agents.append(value)
        elif key in ("allow", "disallow", "crawl-delay", "request-rate") and group is not None:
            in_rules = True
            if key == "crawl-delay":
                group.delays.append(value)
            elif key != "request-rate":
                group.rules.append((key, value))
    return groups


def _names(agent: str, token: str) -> bool:
    """A user-agent line names this product token: the whole token, case-insensitively (RFC 9309 2.2.1), optionally
    followed by a version (`/1.0`) or a space. `RegistryCoffeeBot2` or `coffee-data.v2` is another crawler's."""
    return re.fullmatch(rf"{re.escape(token)}(?:[/\s].*)?", agent.strip(), re.I | re.S) is not None


# Characters left as written when a path or pattern is normalized for comparison (RFC 9309 2.2.2: compare after
# percent-encoding normalization): RFC 3986's reserved characters, which change a URL's meaning when encoded.
_SAFE = "/?#[]@!$&'()*+,;=:~"


def _normalize(path: str) -> str:
    return quote(unquote(path), safe=_SAFE)


@dataclass(frozen=True)
class _Rule:
    allow: bool
    pattern: str  # normalized, as written otherwise; its length is its specificity (RFC 9309 2.2.2)
    parts: tuple[str, ...]  # the normalized literal runs between its `*` wildcards
    anchored: bool  # a final `$`: the path ends where the pattern does

    def matches(self, target: str) -> bool:
        """Whether the pattern matches the target from its start, without backtracking: each literal run is searched
        for once, from where the one before it ended, and taken at its leftmost place (a `*` matches any run, so the
        leftmost place is always as good as a later one). A regex of `.*`s backtracks, polynomially in the
        wildcards: a hostile robots.txt (`/*a*a*a*a*a*a*a*X`) could stall a worker on every can_fetch."""
        first, *rest = self.parts
        if not rest:
            return target == first if self.anchored else target.startswith(first)
        if not target.startswith(first):
            return False
        pos = len(first)
        middle, last = (rest[:-1], rest[-1]) if self.anchored else (rest, None)
        for part in middle:
            found = target.find(part, pos)
            if found < 0:
                return False
            pos = found + len(part)
        return last is None or (len(target) - len(last) >= pos and target.endswith(last))


def _rule(kind: str, value: str) -> _Rule | None:
    """An allow or disallow line; None for an empty one (`Disallow:` matches nothing). `*` matches any run of
    characters and a final `$` anchors the end of the path (RFC 9309 2.2.3); the rest is literal. The pattern is
    split on its `*`s and final `$` as written, before percent-decoding, so `%2A` and `%24` stay a literal `*`
    and `$` instead of becoming wildcard syntax."""
    if not value:
        return None
    body, anchored = (value[:-1], True) if value.endswith("$") else (value, False)
    parts = tuple(_normalize(part) for part in body.split("*"))
    return _Rule(kind == "allow", "*".join(parts) + ("$" if anchored else ""), parts, anchored)


def _resolved(url: str) -> str:
    """`url` with its path's `..` and `.` parts resolved, encoded ones too; as given when it has none."""
    parts = urlparse(url)
    path = unquote(parts.path)
    if not {"..", "."} & set(path.split("/")):
        return url
    end = "/" if path.endswith(("/", "/.", "/..")) else ""
    return parts._replace(path=quote("/" + posixpath.normpath(path).strip("/") + end)).geturl()


def _target(url: str) -> str:
    """The part of a URL robots.txt rules match: its path (with any `;params`: urlsplit, not urlparse, which moves
    them out of the path) and query, normalized ("/" for an empty path)."""
    u = urlsplit(url)
    return _normalize((u.path or "/") + (f"?{u.query}" if u.query else ""))


def _verdict(rules: list[_Rule], target: str) -> bool:
    """RFC 9309 2.2.2: the matching rule with the longest pattern decides; on a tie between an allow and a disallow,
    allow (the least restrictive). No matching rule allows."""
    best: _Rule | None = None
    for r in rules:
        if r.matches(target) and (
            best is None or (len(r.pattern), r.allow) > (len(best.pattern), best.allow)
        ):
            best = r
    return best is None or best.allow


# A Crawl-delay's leading number, as written: `10`, `2.5`, `.5`, `1e3` (then anything: `10s` is 10).
_DELAY = re.compile(r"\s*(\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def _delay_seconds(value: str) -> float:
    """A Crawl-delay value in seconds: its leading number. When none parses (`ten`, `-5`, an empty value) it is
    infinite, so the cap (MAX_CRAWL_DELAY) applies: a delay we can't read is never ignored."""
    m = _DELAY.match(value)
    return math.inf if m is None else float(m.group())  # float("1e999") is inf: capped like any long delay


class RobotsRules:
    """A host's robots.txt, for us (RFC 9309), evaluated here rather than by urllib.robotparser, which takes the
    first matching rule and has no wildcards.

    Which groups apply (2.2.1): those naming RegistryCoffeeBot, the token we send, combined; or, when none does, the
    `*` groups. Groups naming the old token, `coffee-data`, apply too (with no `*` fallback of their own). A URL is
    fetched only if every applicable rule set allows it: longest match decides, allow on a tie (2.2.2), with the `*`
    and `$` wildcards (2.2.3). /robots.txt itself is always allowed (2.2.2).

    crawl_delay: the longest Crawl-delay those groups ask, in seconds (math.inf when one doesn't parse), or None;
    crawl_delay_asked: that value as written. refused_with: the 401 or 403 that disallowed everything, if one did."""

    def __init__(
        self, lines: Iterable[str] = (), disallow_all: bool = False, refused_with: int | None = None
    ) -> None:
        self.disallow_all = disallow_all
        self.refused_with = refused_with
        groups = _robots_groups(lines)
        current, old = ([g for g in groups if any(_names(a, t) for a in g.agents)] for t in ROBOTS_TOKENS)
        selected = [current or [g for g in groups if "*" in g.agents]] + ([old] if old else [])
        self._rule_sets: list[list[_Rule]] = [
            [r for g in gs for kind, value in g.rules if (r := _rule(kind, value)) is not None]
            for gs in selected
        ]
        asked = [d for gs in selected for g in gs for d in g.delays]
        self.crawl_delay: float | None = None
        self.crawl_delay_asked: str | None = None
        if asked:
            self.crawl_delay, self.crawl_delay_asked = max((_delay_seconds(d), d) for d in asked)

    def can_fetch(self, url: str) -> bool:
        if self.disallow_all:
            return False
        target = _target(url)
        if target == "/robots.txt":
            return True
        # `/product/../wp-admin/x` is asked for as `/wp-admin/x` (httpx and servers resolve it): the rules must allow both
        targets = {target, _target(_resolved(url))}
        return all(_verdict(rules, t) for rules in self._rule_sets for t in targets)


@dataclass
class RequestStats:
    """What one tracked unit of work (a roaster's fetch) asked of the network: kept per thread by `track()`."""

    requests: int = 0  # every HTTP attempt, retries and robots.txt included
    pages: int = 0  # 200 responses other than robots.txt: listing pages, and any per-product or sitemap fetch
    retries: int = 0  # attempts after the first for one URL
    rate_limited: int = 0  # 429 responses
    statuses: Counter = field(default_factory=Counter)  # HTTP status -> responses; a network error has none
    # block_record() of each 202/403/429/430/503 or other challenge (is_challenge), the first 20
    blocks: list[dict] = field(default_factory=list)
    # Each host asked of whose robots.txt names a Crawl-delay for us: {host, asked (as written), applied_s (the
    # spacing used between its requests), capped (asked more than MAX_CRAWL_DELAY)}
    crawl_delays: list[dict] = field(default_factory=list)
    # transport_record() of each request that got no HTTP response, the first 20
    transport_errors: list[dict] = field(default_factory=list)
    # Each host whose robots.txt this fetch's requests went by: {host, source (live: fetched in this job; cached: a
    # stored copy, used because the live one was unreachable), fetched_at and age_s of the copy, its HTTP status, and
    # body (only on the fetch that fetched it live, so each body is stored once)}
    robots: list[dict] = field(default_factory=list)

    def note(
        self,
        status: int | None,
        retry: bool = False,
        page: bool = True,
        response: httpx.Response | None = None,
        robots: dict | None = None,
    ) -> None:
        if (
            response is not None
            and (status in LOGGED_BLOCK_STATUSES or is_challenge(response))
            and len(self.blocks) < MAX_BLOCKS_PER_FETCH
        ):
            self.blocks.append(block_record(response, robots))
        self.requests += 1
        self.retries += retry
        if status is not None:
            self.statuses[status] += 1
            self.rate_limited += status == 429
            self.pages += page and status == 200

    def note_delay(self, record: dict) -> None:
        if all(d["host"] != record["host"] for d in self.crawl_delays):
            self.crawl_delays.append(record)

    def note_transport(self, record: dict) -> None:
        if len(self.transport_errors) < MAX_TRANSPORT_ERRORS_PER_FETCH:
            self.transport_errors.append(record)

    def note_robots(self, record: dict) -> None:
        """Once per host per fetch; a later record with the body (the live fetch itself) fills it in."""
        for d in self.robots:
            if d["host"] == record["host"]:
                if (
                    d.get("body") is None
                    and record.get("body") is not None
                    and d["source"] == record["source"]
                ):
                    d["body"] = record["body"]
                return
        self.robots.append(dict(record))


def stored_body(text: str | None) -> str | None:
    """The robots.txt body to store: the whole file up to ROBOTS_BODY_MAX_BYTES, cut at the end of its last complete
    line, so no rule is stored half-written (a cut `Allow: /private/public-only` would read as `Allow: /private/`).
    A file with no line break inside the limit stores nothing (None): a copy that would read as no rules is never
    kept. A copy that was cut is followed exactly as stored (the rules past the cut are lost to it)."""
    if text is None:
        return None
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= ROBOTS_BODY_MAX_BYTES:
        return text
    end = raw.rfind(b"\n", 0, ROBOTS_BODY_MAX_BYTES)
    return raw[: end + 1].decode("utf-8", "ignore") if end >= 0 else None


def robots_host_key(netloc: str) -> str:
    """One spelling per host for PoliteClient.robots_used: lower case, IDNA (punycode), no default :443, so a
    response's normalized host (httpx) finds the record its URL's spelling made."""
    key = netloc.strip().lower()
    if key.endswith(":443"):
        key = key[:-4]
    try:
        return key.encode("idna").decode("ascii")
    except UnicodeError:
        return key


def _is_rules_answer(status: int) -> bool:
    """An answer about the rules (not challenged): any 2xx (the file), a 401/403 (disallow everything), or any other
    4xx but a block (no robots.txt: no restrictions, RFC 9309)."""
    return 200 <= status < 300 or (400 <= status < 500 and status not in BLOCK_STATUSES)


def robots_rules(status: int, body: str | None) -> RobotsRules | None:
    """The rules an answer about robots.txt gives (_is_rules_answer), live or a stored copy alike: a 2xx's body is
    parsed (RFC 9309 2.3.1.1: a 204, or one with no rules, allows everything), a 401 or 403 disallows everything,
    and any other 4xx means there is no robots.txt (None: no restrictions)."""
    if 200 <= status < 300:
        return RobotsRules((body or "").splitlines())
    if status in (401, 403):
        return RobotsRules(disallow_all=True, refused_with=status)
    return None


class _Unreachable(Exception):
    """robots.txt got no answer (or a 5xx that isn't a pause) and a stored copy may stand in: _robots_for decides.
    error: the RobotsUnavailable to raise if no copy does."""

    def __init__(self, error: RobotsUnavailable) -> None:
        super().__init__(str(error))
        self.error = error


def _hostname(url: str) -> str | None:
    """The URL's host, or None for a URL too malformed to parse (httpx refuses it when it is sent)."""
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


class PoliteClient:
    def __init__(
        self,
        min_interval: float = 1.0,
        timeout: float = 15.0,
        retries: int = 3,
        transport: httpx.BaseTransport | None = None,
        limiters: dict[str, PlatformLimiter] | None = None,
        max_response_bytes: int | None = None,
        deadline_s: float | None = None,
        schedule_only_ok: bool = False,
        robots_copies: dict[str, dict] | None = None,
        clock: Callable[[], datetime] | None = None,
        redact_hosts: bool | None = None,
        max_request_s: float | None = MAX_REQUEST_S,
        opted_out: Iterable[str] = (),
    ):
        from .registry import host_key

        # The addresses of the shops that opted out (roaster_list.opted_out_hosts), read once by the job that builds
        # this client: no request goes to one, on the first hop or a redirect's.
        self.opted_out = frozenset(host_key(n) for h in opted_out for n in _host_spellings(h))
        self.min_interval = min_interval
        # The longest one request may take in total (netguard.MAX_REQUEST_S), on top of the per-read timeout.
        self.max_request_s = max_request_s
        # redact_hosts: this client's own log lines never name a host or URL (`<host>` instead, and a failure by its
        # class and HTTP status, not its message). Always on for a client allowed a schedule-only host (the importers
        # job's, whose log is a public repository's run and must never carry Royal's address:
        # importers.royal_listing_url): it can't be turned off there. The crawl's clients keep naming hosts, but never
        # a schedule-only one (_log_host).
        self.redact_hosts = schedule_only_ok or bool(redact_hosts)
        # host -> the newest robots.txt stored for it ({fetched_at, status, body}: ingest.robots_copies), used only
        # when its live robots.txt is unreachable and the copy is at most ROBOTS_COPY_MAX_AGE_S old
        self.robots_copies = robots_copies or {}
        self._now = clock or (lambda: datetime.now(UTC))
        # host -> the robots.txt record its rules came from in this job (RequestStats.robots, without the body)
        self.robots_used: dict[str, dict] = {}
        # Only the scheduled importers job builds a client that may reach SCHEDULE_ONLY_HOSTS; every other one (the
        # crawl, the probe, discovery) refuses them outright, robots.txt included (ScheduleOnlyHost).
        self.schedule_only_ok = schedule_only_ok
        # deadline_s: seconds from now after which no request is sent (DeadlineReached): the crawl job's window, so a
        # catalog still being read when it ends stops there and is stored as partial, instead of running past the job.
        self.deadline = None if deadline_s is None else time.monotonic() + deadline_s
        self.max_response_bytes = max_response_bytes or MAX_RESPONSE_BYTES
        # Platform-wide budgets (ratelimit.py), keyed by adapter name; for_platform() applies one.
        self.limiters = limiters or {}
        self._limiter: PlatformLimiter | None = None
        self.retries = retries
        limits = httpx.Limits(max_connections=256, max_keepalive_connections=64)
        self._client = httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/html;q=0.9, */*;q=0.5"},
            timeout=httpx.Timeout(timeout, pool=120.0),
            follow_redirects=False,
            # Every connection goes through netguard's address check, pinned to the address it vetted. No proxy
            # from the environment: a proxy would resolve names itself, out of the check's reach.
            transport=transport if transport is not None else guarded_transport(limits),
            limits=limits,
            trust_env=False,
        )
        self._robots: dict[str, RobotsRules | None] = {}
        # host -> (when to ask its robots.txt again, why it didn't answer)
        self._robots_down: dict[str, tuple[float, RobotsUnavailable]] = {}
        self._robots_locks: dict[
            str, threading.Lock
        ] = {}  # one robots.txt request per unknown host at a time
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._local = threading.local()  # shared by for_platform() views, so their requests are counted too

    @contextlib.contextmanager
    def track(self) -> Iterator[RequestStats]:
        """Count this thread's requests until the block ends (the client is shared by every worker thread)."""
        prev, self._local.stats = getattr(self._local, "stats", None), RequestStats()
        try:
            yield self._local.stats
        finally:
            self._local.stats = prev

    @contextlib.contextmanager
    def last_try(self, last: bool = True) -> Iterator[None]:
        """Mark this thread's fetch, until the block ends, as the store's last try in this pass (ingest.run's final
        round): an adapter that defers on a pause reads what it can instead (squarespace: the shop paths without
        the sitemap)."""
        prev, self._local.last_try = getattr(self._local, "last_try", False), last
        try:
            yield
        finally:
            self._local.last_try = prev

    @property
    def is_last_try(self) -> bool:
        return bool(getattr(self._local, "last_try", False))

    def _note(
        self,
        status: int | None,
        retry: bool = False,
        page: bool = True,
        response: httpx.Response | None = None,
    ) -> None:
        if (stats := getattr(self._local, "stats", None)) is not None:
            robots = None
            if response is not None:
                try:
                    robots = self.robots_used.get(
                        robots_host_key(response.request.url.netloc.decode("ascii"))
                    )
                except RuntimeError:  # a response built without a request (tests)
                    robots = None
            stats.note(status, retry, page, response, robots)

    def _note_transport(self, url: str, e: BaseException, robots_request: bool) -> None:
        if (stats := getattr(self._local, "stats", None)) is not None:
            stats.note_transport(transport_record(url, e, robots_request))

    def _note_robots(self, host: str, body: str | None = None) -> None:
        rec = self.robots_used.get(robots_host_key(host))
        if rec is not None and (stats := getattr(self._local, "stats", None)) is not None:
            stats.note_robots(rec | {"body": body})

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PoliteClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def for_platform(self, name: str) -> PoliteClient:
        """This client with `name`'s platform-wide limiter applied to every request it sends (robots.txt too),
        on top of per-host spacing. A view sharing the connection pool and state: close the original, not it."""
        limiter = self.limiters.get(name)
        if limiter is None or limiter is self._limiter:
            return self
        view = copy.copy(self)
        view._limiter = limiter
        return view

    def with_max_response(self, max_bytes: int) -> PoliteClient:
        """This client with another response cap (sitemaps: up to 50 MB by the protocol). A view sharing the
        connection pool and state, as for_platform: close the original, not it."""
        if max_bytes == self.max_response_bytes:
            return self
        view = copy.copy(self)
        view.max_response_bytes = max_bytes
        return view

    def _send(self, url: str, params: dict | None = None) -> httpx.Response:
        if self._limiter is None:
            with request_deadline(self.max_request_s):  # connect to last byte (netguard.MAX_REQUEST_S)
                return self._read(
                    self._client.send(self._client.build_request("GET", url, params=params), stream=True)
                )
        # the time left before the deadline: a platform pause that would end past it isn't waited out (DeadlineReached)
        within = None if self.deadline is None else self.deadline - time.monotonic()
        with self._limiter.slot(urlparse(url).hostname, patient=self.is_last_try, within=within):
            # a platform's cooldown or a store's pause (at most MAX_STORE_WAIT) may have passed the deadline
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise DeadlineReached(f"the run's deadline passed before {url}")
            with request_deadline(self.max_request_s):
                r = self._client.send(self._client.build_request("GET", url, params=params), stream=True)
                self._limiter.record(
                    r
                )  # inside the slot: a 429's cooldown is set before the next request starts
                return self._read(r)

    def _read(self, r: httpx.Response) -> httpx.Response:
        """The streamed response's body, read up to max_response_bytes (ResponseTooLarge past it), and the response
        freed as soon as its caller drops it: an httpx response refers to itself through its stream (a reference
        cycle), so without this every body waited for Python's full garbage collection, and 32 workers' pages piled
        up between collections (2026-11-02: RSS grew across a generic crawl until the OOM kill)."""
        cap = self.max_response_bytes
        try:
            size = r.headers.get("content-length", "")
            if size.isdigit() and int(size) > cap:
                raise ResponseTooLarge(
                    f"response over {cap >> 20} MiB ({int(size)} bytes): {r.url}", status=r.status_code
                )
            chunks, n = [], 0
            for chunk in r.iter_bytes():
                n += len(chunk)
                if n > cap:
                    raise ResponseTooLarge(f"response over {cap >> 20} MiB: {r.url}", status=r.status_code)
                if (left := remaining()) is not None and left <= 0:  # any transport, not only the guarded one
                    raise RequestTooSlow(
                        f"over {self.max_request_s:.0f} s in total: {r.url}", request=r.request
                    )
                chunks.append(chunk)
            r._content = b"".join(chunks)
        finally:
            r.close()
            r.stream = httpx.ByteStream(b"")  # breaks the response <-> stream cycle
        return r

    def _allowed(self, url: str) -> bool:
        host = urlparse(url).netloc
        with self._lock:
            known = host in self._robots
            host_lock = None if known else self._robots_locks.setdefault(host, threading.Lock())
        if host_lock is not None:
            with host_lock:  # concurrent first requests to a host share one robots.txt request
                with self._lock:
                    known = host in self._robots
                    down = self._robots_down.get(host)
                if not known:
                    if down is not None and time.monotonic() < down[0]:
                        raise RobotsUnavailable(
                            f"{down[1]} (recently); not fetching without it",
                            down[1].unreachable,
                            down[1].status,
                            down[1].challenge,
                            max(0.0, down[0] - time.monotonic()),
                            http_status=down[1].http_status,
                            kind=down[1].kind,
                        )
                    # raises RobotsUnavailable: nothing is fetched. body: the live file, stored with this fetch
                    rules, body = self._robots_for(host)
                    if (delay := self._crawl_delay(host, rules)) is not None and delay["capped"]:
                        log.warning(
                            "%s: robots.txt Crawl-delay %r capped at %.0f s",
                            self._log_host(host),
                            delay["asked"],
                            delay["applied_s"],
                        )
                    with self._lock:
                        self._robots[host] = rules
                        self._robots_down.pop(host, None)
                        # Known from now on: no robots.txt request left to share.
                        self._robots_locks.pop(host, None)
                    self._note_robots(host, body)
        self._note_robots(host)  # every fetch whose requests went by the host's rules records which copy
        rp = self._robots[host]
        return rp is None or rp.can_fetch(url)

    def _opted_out(self, url: str) -> bool:
        from .registry import host_key

        return bool(self.opted_out) and any(host_key(n) in self.opted_out for n in _host_spellings(url))

    def _log_host(self, host: str) -> str:
        """The host as this client's log lines name it: `<host>` when redact_hosts is set, or when it is a host only
        the scheduled importers job may fetch, whatever the client."""
        return "<host>" if self.redact_hosts or schedule_only_host(host) else host

    def _log_error(self, e: BaseException, host: str) -> str:
        """An error about `host` as this client's log lines give it: its message, or, where _log_host redacts the
        host, its class and the HTTP status it carries (a message can name the host or URL)."""
        if self._log_host(host) == host:
            return str(e)
        code = getattr(e, "http_status", None) or getattr(e, "status", None)
        return f"{type(e).__name__}" + (f", HTTP {code}" if code else "")

    def _crawl_delay(self, host: str, rules: RobotsRules | None) -> dict | None:
        """The Crawl-delay record for a host whose robots.txt asks one: the spacing its requests get is the larger of
        the delay, capped at MAX_CRAWL_DELAY, and min_interval. A value with no leading number gets the cap: a delay
        is never ignored."""
        if rules is None or rules.crawl_delay is None:
            return None
        asked, capped = rules.crawl_delay, rules.crawl_delay > MAX_CRAWL_DELAY
        applied = max(self.min_interval, min(asked, MAX_CRAWL_DELAY))
        return {"host": host, "asked": rules.crawl_delay_asked, "applied_s": applied, "capped": capped}

    def _disallows_site(self, url: str) -> bool:
        """The host's robots.txt file disallows the whole site (/) to us: a closed store (SiteDisallowed). Not a
        robots.txt answered with 401 or 403, which is a refusal (often an edge challenge), not the store's rules."""
        rp = self._robots.get(urlparse(url).netloc)
        if rp is None or rp.disallow_all:
            return False
        return not rp.can_fetch(urlparse(url)._replace(path="/", query="", fragment="").geturl())

    def _robots_for(self, host: str) -> tuple[RobotsRules | None, str | None]:
        """The host's rules, and the body to store when they came live (RequestStats.robots). Sets robots_used[host]
        to the record of where they came from: `live`, or `cached` (a stored copy, used only when the live robots.txt
        was unreachable: _fetch_robots raised _Unreachable)."""
        try:
            rules, status, body = self._fetch_robots(host)
        except _Unreachable as u:
            copy = self._usable_copy(host)
            if copy is None:
                raise u.error from u.__cause__
            age = (self._now() - copy["fetched_at"]).total_seconds()
            log.warning("%s: robots.txt unreachable (%s); using the copy from %s (%.1f days old)",
                        self._log_host(host), self._log_error(u.error, host), copy["fetched_at"].isoformat(),
                        age / 86400)  # fmt: skip
            self.robots_used[robots_host_key(host)] = {"host": host, "source": "cached", "fetched_at": copy["fetched_at"],
                                      "age_s": round(age, 1), "status": copy["status"]}  # fmt: skip
            return robots_rules(copy["status"], copy.get("body")), None
        now = self._now().replace(microsecond=0)
        self.robots_used[robots_host_key(host)] = {
            "host": host,
            "source": "live",
            "fetched_at": now,
            "age_s": 0.0,
            "status": status,
        }
        return rules, body

    def _usable_copy(self, host: str) -> dict | None:
        """The stored copy of the host's robots.txt, if there is one at most ROBOTS_COPY_MAX_AGE_S old (and not from
        the future: a copy is never newer than now)."""
        copy = self.robots_copies.get(host)
        if copy is None or copy.get("fetched_at") is None or copy.get("status") is None:
            return None
        if 200 <= copy["status"] < 300 and copy.get("body") is None:
            # a 2xx record without its file (the fetches that only went by it, or a cut that left nothing) is no
            # copy of the rules: read as one, it would allow everything
            return None
        age = (self._now() - copy["fetched_at"]).total_seconds()
        return copy if 0 <= age <= ROBOTS_COPY_MAX_AGE_S else None

    def _fetch_robots(self, host: str) -> tuple[RobotsRules | None, int, str | None]:
        """The host's rules: a 2xx is parsed (RFC 9309 2.3.1.1: a 204, or a 2xx with no rules in its body, allows
        everything), a 401 or 403 disallows everything, and any other 4xx (404, 400, 410...) means it has no
        robots.txt (no restrictions, RFC 9309). Anything else isn't an answer about robots.txt: an edge's challenge,
        whatever its status (SiteGround's 202, or a 2xx or any 4xx, 401 and 403 included, with a challenge header,
        such as Cloudflare's 403 with `cf-mitigated: challenge`), a 1xx or 3xx (a redirect without a location), a
        429, 430 or 5xx, or a network error raises RobotsUnavailable and is remembered for ROBOTS_RETRY_AFTER (a
        pause: its wait): nothing is ever fetched from a host without its rules.

        Returns the rules (from the whole file), the HTTP status and the body to store (stored_body: a 2xx's, cut at
        its last complete line within ROBOTS_BODY_MAX_BYTES; None otherwise). When
        the file was unreachable (no response: a timeout, a refused or reset connection, TLS, DNS; or a 5xx that
        isn't a pause), raises _Unreachable instead, so _robots_for may use a stored copy; with none, its
        RobotsUnavailable is raised as before."""
        try:
            r = self._follow(f"https://{host}/robots.txt", robots=True)
        except httpx.PoolTimeout as e:  # our own connection pool was busy: says nothing about the host
            raise RobotsUnavailable(
                f"robots.txt for {host} not sent ({type(e).__name__}: {e})", kind="pool_timeout"
            ) from e
        except ResponseTooLarge as e:
            # Not a robots.txt (a catch-all page, or a runaway one): remembered like a 5xx, so the host's later
            # fetches don't each download it again up to the cap.
            err = RobotsUnavailable(
                f"robots.txt for {host} too large ({e})", http_status=e.status, kind="too_large"
            )
            cause: Exception | None = e
            no_answer = False  # an answer, just not a robots.txt: never stands in for a copy
        except httpx.HTTPError as e:
            # DNS failure, refused or timed-out connection to this host itself (not a host it redirected to): down.
            hostname = urlparse(f"https://{host}").hostname
            try:
                failed_host: str | None = e.request.url.host
            except RuntimeError:  # raised without a request attached
                failed_host = hostname
            # The total limit running out while connecting is our own time, not the host's: never "unreachable",
            # and no stored copy stands in for it (no_answer below).
            ours = ran_out_connecting(e)
            unreachable = (
                isinstance(e, httpx.ConnectError | httpx.ConnectTimeout)
                and failed_host == hostname
                and not ours
            )
            phase = transport_phase(e)
            err = RobotsUnavailable(
                f"robots.txt for {host} failed ({type(e).__name__}: {e}; phase {phase})",
                unreachable,
                kind=None if phase == "other" else phase,
            )
            cause = e
            # no response at all (not our redirect handling: too many redirects, an unsupported scheme)
            no_answer = (
                isinstance(e, httpx.TransportError)
                and not isinstance(e, httpx.UnsupportedProtocol)
                and not ours
            )
        else:
            no_answer = False
            challenged = is_challenge(r)
            if not challenged and _is_rules_answer(r.status_code):
                # The live rules always come from the whole file, as before; only the stored copy is cut
                text = r.text if 200 <= r.status_code < 300 else None
                return robots_rules(r.status_code, text), r.status_code, stored_body(text)
            # A challenge page standing in for robots.txt is no answer about the rules (run 2026-11-02: SiteGround's
            # 202 was read as "no robots.txt"); neither is a 1xx, a 3xx without a location, a 429/430 or a 5xx. The
            # host is unavailable for now.
            why = f"answered {r.status_code}" + (" (a challenge)" if challenged else "")
            block = r.status_code in BLOCK_STATUSES and not challenged
            paused = None if challenged else server_pause(r)  # a 5xx with a long Retry-After: a pause too
            status = r.status_code if challenged or block or paused is not None else None
            # a 5xx that is neither a pause nor a challenge: the server couldn't serve the file (RFC 9309 2.3.1.4)
            no_answer = 500 <= r.status_code < 600 and not (challenged or block or paused is not None)
            wait = paused
            if block:  # a pause: asked again once it has passed (at most MAX_STORE_WAIT), the store deferred till then
                wait = asked_wait(r)
                wait = ROBOTS_BLOCK_RETRY_AFTER if wait is None else store_wait(wait)
            kind = "challenge" if challenged else "block" if block else "http"
            err = RobotsUnavailable(
                f"robots.txt for {host} {why}",
                status=status,
                challenge=challenged,
                wait=wait,
                http_status=r.status_code,
                kind=f"{kind}_{r.status_code}",
            )
            cause = None
        # This fetch fails (the deferred rounds and the retry pass try again) and the host stays unknown, asked again
        # after ROBOTS_RETRY_AFTER (a block: its wait), so a site whose robots.txt never answers is never crawled.
        final = RobotsUnavailable(
            f"{err}; not fetching without it",
            err.unreachable,
            err.status,
            err.challenge,
            err.wait,
            http_status=err.http_status,
            kind=err.kind,
        )
        if no_answer and self._usable_copy(host) is not None:
            raise _Unreachable(final) from cause  # _robots_for uses the copy: not remembered as down
        with self._lock:
            until = ROBOTS_RETRY_AFTER if err.wait is None else err.wait
            self._robots_down[host] = (time.monotonic() + until, err)
        raise final from cause

    def _wait_turn(self, host: str) -> None:
        """Wait for the host's turn: min_interval after its last request, or its robots.txt Crawl-delay (up to
        MAX_CRAWL_DELAY) when that is longer. A Crawl-delay turn that falls after the deadline isn't waited for:
        DeadlineReached, at once, so a slow store never holds a worker past the deadline."""
        delay = self._crawl_delay(host, self._robots.get(host))  # derived from the host's rules: one source
        interval = delay["applied_s"] if delay else self.min_interval
        if delay and (stats := getattr(self._local, "stats", None)) is not None:
            stats.note_delay(delay)  # before the deadline check: a fetch it stops is the one this explains
        with self._lock:
            now = time.monotonic()
            due = self._last.get(host, 0.0) + interval
            if self.deadline is not None and interval > self.min_interval and due > self.deadline:
                raise DeadlineReached(
                    f"the run's deadline passes before {host}'s Crawl-delay ({interval:.0f} s)"
                )
            self._last[host] = max(now, due)
        if due > now:
            time.sleep(due - now)

    def _send_retrying(self, url: str, params: dict | None = None, page: bool = True) -> httpx.Response:
        """_send with the client's retries: the last response (a RETRY_STATUSES one once retries run out), or the
        last attempt's network error. Every attempt, robots.txt's too, waits its per-host turn (_wait_turn), so a
        store's first catalog request comes at least min_interval after its robots.txt. Every attempt is counted in
        the thread's RequestStats; page: whether a 200 counts as a page (robots.txt doesn't)."""
        host = urlparse(url).netloc
        for attempt in range(self.retries):
            last = attempt == self.retries - 1
            self._wait_turn(host)
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise DeadlineReached(f"the run's deadline passed before {url}")
            asked: float | None = None  # the response's Retry-After, in seconds
            try:
                r = self._send(url, params)
            except ResponseTooLarge as e:  # an answer, but never retried: counted with its status
                self._note(e.status, retry=attempt > 0, page=page)
                raise
            except httpx.HTTPError as e:
                self._note(None, retry=attempt > 0, page=page)
                self._note_transport(url, e, robots_request=not page)
                # a refused address won't change on a retry, and a server past the total limit would hold the
                # worker as long again (netguard)
                if last or isinstance(e, RefusedAddress) or too_slow(e):
                    raise
            else:
                self._note(r.status_code, retry=attempt > 0, page=page, response=r)
                # an edge's challenge (a challenge header, on a 503 too) is a refusal: never retried (is_challenge)
                if r.status_code not in RETRY_STATUSES or last or is_challenge(r):
                    return r
                if self._limiter is not None and r.status_code in BLOCK_STATUSES:
                    continue  # the limiter's platform-wide cooldown is the wait; don't idle this worker too
                asked = asked_wait(r)
                if asked is not None and asked > MAX_RETRY_WAIT:
                    # never sooner than asked (up to MAX_STORE_WAIT): the store is deferred past it (ingest.run), a
                    # 500/502/504's too (server_pause)
                    return r
            time.sleep(jittered(asked if asked is not None else 2**attempt))
        raise ValueError("retries must be >= 1")

    def _refuse_host(self, url: str, history: list[httpx.Response]) -> None:
        """Raise for a hop (history: the redirects that led to it) to a host this client never asks anything of."""
        if not self.schedule_only_ok and schedule_only_host(url):
            # the message never parses the URL again: a malformed one is refused as cleanly as any other
            raise ScheduleOnlyHost("refused: a host only the scheduled importers job may fetch")
        if ip_literal(_hostname(url)):  # every hop: a roaster has a name (netguard)
            raise RefusedAddress("refused: an IP address, not a host name")
        if self._opted_out(url):  # before robots.txt: nothing at all is asked of it
            raise OptedOutHost(_hostname(url) or "", history[-1].status_code if history else None)

    def _follow(self, url: str, params: dict | None = None, robots: bool = False) -> httpx.Response:
        """Follow redirects ourselves so each catalog hop checks its own robots rules and host budget.

        Robots redirects are the bootstrap exception: the redirected resource supplies the original host's rules,
        so consulting those rules before fetching it would recurse. They are still spaced and limited per host.
        """
        history: list[httpx.Response] = []
        bare = lambda u: urlparse(u)._replace(query="", fragment="").geturl()  # noqa: E731
        # URLs (without query) that redirected us away while carrying our params.
        sent_params: set[str] = set()
        robots_host = _hostname(url) or ""  # robots.txt's rules come only from this host's site
        for hop in range(MAX_REDIRECTS + 1):
            self._refuse_host(url, history)
            if robots and hop and not on_site(_hostname(url), robots_host):
                # a redirect off the host's site is no answer about its rules: robots.txt unavailable (_fetch_robots)
                raise OffSiteRedirect("refused: robots.txt redirected off the host's site")
            if not robots and not self._allowed(url):
                blocked = SiteDisallowed(url) if self._disallows_site(url) else Blocked(url)
                if (rules := self._robots.get(urlparse(url).netloc)) is not None:
                    blocked.robots_status = rules.refused_with
                raise blocked
            r = self._send_retrying(url, params, page=not robots)
            if r.status_code not in (301, 302, 303, 307, 308) or not r.headers.get("location"):
                r.history = history
                return r
            if hop == MAX_REDIRECTS:
                raise httpx.TooManyRedirects(f"too many redirects for {url}", request=r.request)
            target = urljoin(str(r.url), r.headers["location"])
            if urlparse(target).scheme not in ("http", "https"):
                raise httpx.UnsupportedProtocol(f"unsupported redirect URL {target}", request=r.request)
            # A location with its own query replaces ours; one without keeps ours, so a redirect that drops
            # page/per_page doesn't silently shrink a paged catalog. But never send our params back to a URL that
            # redirected us away with them: a site that only strips the query would loop.
            if params:
                sent_params.add(bare(str(r.url)))
            if urlparse(target).query or bare(target) in sent_params:
                params = None
            history.append(r)
            url = target
        raise AssertionError("unreachable")

    def get(self, url: str, **params: str | int | float | bool | None) -> httpx.Response:
        r = self._follow(url, params or None)
        if r.status_code in RETRY_STATUSES:
            raise httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
        return r

    # Every JSON body is decoded with scrub_surrogates, so a store's lone surrogate never reaches a stored row.
    def get_json(self, url: str, **params: str | int | float | bool | None) -> Any:
        """JSON body on a 200 with a JSON payload, else None (for probing, where a miss is an answer)."""
        r = self.get(url, **params)
        if r.status_code != 200:
            return None
        try:
            return scrub_surrogates(r.json())
        except ValueError:
            return None

    def catalog_json(self, url: str, **params: str | int | float | bool | None) -> Any:
        """For catalog paths that may or may not exist: None on 404 (try another path); NotCatalog on a 200
        that isn't JSON; FetchError on any other status, a network error or a robots block."""
        try:
            r = self.get(url, **params)
        except httpx.HTTPError as e:
            raise FetchError(wrapped_message(e, url)) from e
        if err := challenge_error(r, url):
            raise err
        if why := unavailable_reason(r):
            raise Unavailable(why)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise FetchError(f"HTTP {r.status_code} {url}", status=r.status_code)
        try:
            return scrub_surrogates(r.json())
        except ValueError as e:
            raise NotCatalog(f"not JSON: {url}") from e

    def fetch_json(self, url: str, **params: str | int | float | bool | None) -> Any:
        """JSON body, or FetchError: for catalog pages, where a miss must never look like an empty catalog."""
        return self.fetch_json_response(url, **params)[0]

    def fetch_json_response(
        self, url: str, **params: str | int | float | bool | None
    ) -> tuple[Any, httpx.Response]:
        """fetch_json, with the response it came from (for its headers: WooCommerce's X-WP-Total)."""
        try:
            r = self.get(url, **params)
        except httpx.HTTPError as e:
            raise FetchError(wrapped_message(e, url)) from e
        if err := challenge_error(r, url):
            raise err
        if why := unavailable_reason(r):
            raise Unavailable(why)
        if r.status_code != 200:
            raise FetchError(f"HTTP {r.status_code} {url}", status=r.status_code)
        try:
            return scrub_surrogates(r.json()), r
        except ValueError as e:
            raise FetchError(f"not JSON: {url}") from e
