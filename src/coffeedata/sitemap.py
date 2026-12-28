"""Read a site's sitemap.xml (following one level of sitemap index)."""

from __future__ import annotations

import logging
import re
from urllib.parse import urlparse, urlsplit

import httpx

from .http import (
    BLOCK_STATUSES,
    Blocked,
    DeadlineReached,
    FetchError,
    PoliteClient,
    block_status,
    challenged,
    is_challenge,
    wrapped_message,
)
from .netguard import on_site

log = logging.getLogger(__name__)

# Matched on the body's bytes, lazily: a sitemap can be tens of MB, and decoding it whole (the old findall over r.text)
# held several copies of it per worker. Every URL on the store's own site is kept (netguard.on_site: a sitemap is
# the store's word about its own pages, never a list of other hosts to fetch). The old 5,000 URLs and 5 sub-sitemaps
# cut large catalogs; the caps below are far above any store's (the largest generic catalog read so far had 533
# products and 596 pages), and a sitemap past one is incomplete (`unread`: stored as partial), never cut silently.
_LOC = re.compile(rb"<loc>\s*([^<\s]+)\s*</loc>", re.I)
# The sitemap protocol allows 50 MB (52,428,800 bytes) uncompressed per file, above the client's usual response cap
# (http.MAX_RESPONSE_BYTES); sitemap requests get this one instead. A larger file is out of spec: ResponseTooLarge.
SITEMAP_MAX_BYTES = 64 * 2**20
MAX_SUB_SITEMAPS = 1_000  # sub-sitemaps read from one index
MAX_SITEMAP_URLS = 500_000  # URLs kept from one store's sitemaps (the protocol allows 50,000 per file)


def _locs(body: bytes) -> list[str]:
    return [m.group(1).decode("utf-8", "replace") for m in _LOC.finditer(body)]


def _on_site(url: str, host: str) -> bool:
    try:
        u = urlsplit(url)
        return u.scheme in ("http", "https") and on_site(u.hostname, host)
    except ValueError:  # a malformed <loc> (a bad IPv6 bracket, a bad port)
        return False


def _site_locs(body: bytes, host: str, what: str) -> tuple[list[str], int]:
    """The <loc>s on the store's own site, and how many others were dropped (counted in the log)."""
    locs = _locs(body)
    kept = [u for u in locs if _on_site(u, host)]
    if len(kept) < len(locs):
        log.warning("%s: %d %s off the store's site, skipped", host, len(locs) - len(kept), what)
    return kept, len(locs) - len(kept)


def _all_off_site(host: str, dropped: int) -> FetchError:
    # Nothing on the store's own site: never an empty catalog (that would delist every product), a failed fetch.
    return FetchError(f"every sitemap URL ({dropped}) is off the store's site {host}")


def _capped(urls: list[str], room: int, host: str, unread: list[str] | None, what: str) -> list[str]:
    """urls cut to `room`; a cut is noted in `unread`, so the fetch is partial, never complete."""
    if len(urls) <= room:
        return urls
    log.warning("%s: over %d sitemap URLs, %d not read", host, MAX_SITEMAP_URLS, len(urls) - room)
    if unread is not None:
        unread.append(f"{len(urls) - room} {what} past the cap of {MAX_SITEMAP_URLS} URLs")
    return urls[:room]


def _get(client: PoliteClient, url: str):
    try:
        return client.get(url)  # Blocked (robots) propagates: it is a FetchError
    except httpx.HTTPStatusError as e:  # a 429/430/5xx the client's retries didn't get past
        raise FetchError(f"HTTP {e.response.status_code} {url}", status=e.response.status_code) from e
    except httpx.HTTPError as e:
        raise FetchError(wrapped_message(e, url)) from e


def _refusal(e: BaseException | None, r: httpx.Response | None = None) -> bool:
    """A pause (429, 430, 503) or an edge's challenge: the store's answer to us, not to this one sitemap, so the
    fetch stops here (ingest.run defers the store, or counts the refusal) instead of reading on without it."""
    if r is not None:
        return r.status_code in BLOCK_STATUSES or is_challenge(r)
    return e is not None and bool(block_status(e) or challenged(e))


# A 401 or 403 is the store refusing us. Only the WooCommerce fallback (declared) stops on one anywhere in its sitemaps:
# it reads the store another way than the one robots.txt turned it from, so any refusal ends it (the bot page: never
# anything behind a password or a challenge). Every other caller keeps skipping a sub-sitemap that answers one.
REFUSAL_STATUSES = (401, 403)


def declared_sitemaps(client: PoliteClient, host: str) -> list[str]:
    """The Sitemap URLs the host's robots.txt names on the store's own site (_on_site: the host or its www twin, as
    every other sitemap URL here), never another site's: a store's own word for where its sitemap is. Its robots.txt is
    already read: this sends nothing."""
    out = []
    for u in client.robots_sitemaps(host):
        if _on_site(u, host):
            out.append(urlparse(u)._replace(scheme="https", fragment="").geturl())
    return out


def _try(client: PoliteClient, url: str, host: str, what: str) -> httpx.Response | FetchError:
    """One of a store's several sitemaps, or, returned, why it was skipped (Blocked: robots.txt disallows it). The
    deadline, a pause or a challenge raises."""
    try:
        return _get(client, url)
    except DeadlineReached:
        raise
    except Blocked as e:
        log.info("%s: %s disallowed by robots.txt, skipped: %s", host, what, url)
        return e
    except FetchError as e:
        if _refusal(e):
            raise
        log.warning("%s: %s unreadable, skipped: %s", host, what, e)
        return e


def _answer_error(r: httpx.Response, url: str, what: str) -> FetchError:
    return FetchError(f"{what} HTTP {r.status_code}: {url}", status=r.status_code, challenge=is_challenge(r))


def _declared(client: PoliteClient, url: str, host: str) -> httpx.Response | FetchError | None:
    """One sitemap robots.txt names: its 200 answer, the error it couldn't be read for, or None (a 404 or 410, or
    disallowed). A pause, a challenge, a 401 or a 403 raises."""
    r = _try(client, url, host, "declared sitemap")
    if isinstance(r, FetchError):
        return None if isinstance(r, Blocked) else r
    if _refusal(None, r) or r.status_code in REFUSAL_STATUSES:
        raise _answer_error(r, url, "sitemap")
    if r.status_code == 200:
        return r
    log.warning("%s: declared sitemap HTTP %d, skipped: %s", host, r.status_code, url)
    return None if r.status_code in (404, 410) else _answer_error(r, url, "sitemap")


def _first_declared(client: PoliteClient, host: str) -> httpx.Response | None:
    """The first sitemap the host's robots.txt names (declared_sitemaps) that answers 200, else None when each answered
    404 or 410 or was disallowed. One that couldn't be read (a 5xx, a timeout, any other status) is skipped for the
    next, but with none read it is the fetch's error, never "no sitemap": that would look like nothing there. A pause,
    a challenge, a 401 or a 403 raises at once."""
    unreadable: FetchError | None = None
    for url in declared_sitemaps(client, host):
        if url.rstrip("/") == f"https://{host}/sitemap.xml":
            continue  # the one that just answered 404
        r = _declared(client, url, host)
        if isinstance(r, httpx.Response):
            return r
        unreadable = unreadable or r
    if unreadable is not None:
        raise unreadable
    return None


def _sub_sitemap(
    client: PoliteClient, sm: str, host: str, unread: list[str], refusals: tuple[int, ...]
) -> httpx.Response | None:
    """A sub-sitemap that answered 200, or None: skipped, and added to `unread` unless robots.txt disallows it and its
    name doesn't say it lists products. A pause, a challenge or a status in `refusals` raises."""
    sub = _try(client, sm, host, "sub-sitemap")
    if isinstance(sub, Blocked):
        if "product" in sm.lower():  # a list of products we can't see
            unread.append(f"{sm} (disallowed by robots.txt)")
        return None
    if isinstance(sub, FetchError):
        unread.append(f"{sm} (HTTP {sub.status})" if sub.status else f"{sm} ({sub})")
        return None
    if _refusal(None, sub) or sub.status_code in refusals:
        raise _answer_error(sub, sm, "sub-sitemap")
    if sub.status_code != 200:
        log.warning("%s: sub-sitemap HTTP %d, skipped: %s", host, sub.status_code, sm)
        unread.append(f"{sm} (HTTP {sub.status_code})")
        return None
    return sub


def sitemap_urls(
    client: PoliteClient, host: str, unread: list[str] | None = None, declared: bool = False
) -> list[str]:
    """Every URL in sitemap.xml and, for a sitemap index, in every sitemap it lists. A 404 means the site has none
    ([]); a robots block, network error or any other status of sitemap.xml itself raises FetchError, so a fetch can't
    mistake "couldn't read it" for "nothing there"; so does a sitemap over SITEMAP_MAX_BYTES (ResponseTooLarge).

    One sub-sitemap that can't be read never fails the rest: one robots.txt disallows is skipped (and, when its name
    says it lists products, added to `unread`); any other failure
    (a 404 or 410, a 5xx, a timeout, a file over the cap) is skipped and its URL added to `unread`, so the caller knows
    the list is incomplete (generic stores the catalog as partial). A 404 or 410 too: the index still lists it, and
    nothing says it held no products, so its products are kept listed (partial), never read as delisted. A pause or a
    challenge (_refusal) still raises: the store is deferred or refused, as for any page.

    declared (only the WooCommerce adapter's fallback, for a store whose robots.txt disallows the Store API): when
    /sitemap.xml is a 404, the sitemaps the store's robots.txt names on its own host (declared_sitemaps: Yoast's
    /sitemap_index.xml) are tried in order, and the first that answers 200 is read. One that answers anything else,
    times out or is disallowed is skipped for the next; a pause, a challenge, a 401 or a 403 still raises, there or on
    any sub-sitemap. With none read because each was a 404, 410 or disallowed, it is as if there were no sitemap ([]);
    one that couldn't be read is the fetch's error. Every other caller reads /sitemap.xml alone, as before."""
    unread = [] if unread is None else unread
    client = client.with_max_response(max(client.max_response_bytes, SITEMAP_MAX_BYTES))
    r = _get(client, f"https://{host}/sitemap.xml")
    if r.status_code == 404 and declared:
        r = _first_declared(client, host) or r
    if r.status_code == 404:
        return []
    if r.status_code != 200:
        raise FetchError(f"sitemap HTTP {r.status_code}", status=r.status_code, challenge=is_challenge(r))
    if b"<sitemapindex" not in r.content:
        kept, dropped = _site_locs(r.content, host, "sitemap URLs")
        if dropped and not kept:
            raise _all_off_site(host, dropped)
        return _capped(kept, MAX_SITEMAP_URLS, host, unread, "sitemap URLs")
    locs = _locs(r.content)
    off = [u for u in locs if not _on_site(u, host)]
    if off and len(off) == len(locs):
        raise _all_off_site(host, len(off))
    if off:  # a sub-sitemap elsewhere isn't read; nothing says it held no products, so the list is incomplete
        log.warning("%s: %d sub-sitemaps off the store's site, not read", host, len(off))
        unread.append(f"{len(off)} sub-sitemaps off the store's site")
    locs = [u for u in locs if _on_site(u, host)]
    if len(locs) > MAX_SUB_SITEMAPS:
        log.warning("%s: %d sub-sitemaps, only the first %d read", host, len(locs), MAX_SUB_SITEMAPS)
    urls: list[str] = []
    dropped_urls = 0
    # Product sitemaps first: Shopify/Woo/BigCommerce name them that way.
    ordered = sorted(locs, key=lambda u: "product" not in u.lower())
    if len(ordered) > MAX_SUB_SITEMAPS:
        unread.append(f"{len(ordered) - MAX_SUB_SITEMAPS} sub-sitemaps past the cap of {MAX_SUB_SITEMAPS}")
    for n, sm in enumerate(ordered[:MAX_SUB_SITEMAPS]):
        if len(urls) >= MAX_SITEMAP_URLS:
            log.warning("%s: over %d sitemap URLs, the rest not read", host, MAX_SITEMAP_URLS)
            unread.append(
                f"{min(len(ordered), MAX_SUB_SITEMAPS) - n} sub-sitemaps past {MAX_SITEMAP_URLS} URLs"
            )
            break
        if (sub := _sub_sitemap(client, sm, host, unread, REFUSAL_STATUSES if declared else ())) is not None:
            kept, dropped = _site_locs(sub.content, host, "sitemap URLs")
            dropped_urls += dropped
            urls.extend(_capped(kept, MAX_SITEMAP_URLS - len(urls), host, unread, f"URLs of {sm}"))
    if dropped_urls and not urls:
        raise _all_off_site(host, dropped_urls)
    return urls
