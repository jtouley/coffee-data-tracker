"""Weekly pipeline: fetch every roaster with a usable storefront, append the raw results to the lake.

Writes (never rewrites): a run manifest (the roasters this ingest sets out to fetch, before the first request),
snapshots (every product, coffee or not), fetches (one row per roaster attempt, ok or error, with its request
diagnostics) and bodies (description text, once per new body_hash). Extract and load only (ELT): nothing is
classified or extracted here. The build (stg_products) decides what is a coffee and its rule attributes, and the
post-load enrichment job (enrich.py) picks Claude's candidates from the raw rows. Re-running for the same run
date only fetches roasters without a successful fetch that day.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import logging
import time
from collections import Counter, deque
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor
from concurrent.futures import wait as wait_any
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from . import crashguard, lineage, registry
from .adapters import fetch_catalog
from .adapters.shopify import Identity, Legacy, PageBlocked, StoreBlocked, identity_key
from .http import (
    BLOCK_STATUSES,
    MAX_STORE_WAIT,
    SERVER_RETRY_STATUSES,
    DeadlineReached,
    FetchError,
    PartialCatalog,
    PoliteClient,
    RequestStats,
    RobotsUnavailable,
    Unavailable,
    asked_wait,
    causes,
    challenged,
    egress_ip,
    failure_kind,
    server_pause,
    store_wait,
)
from .lake import Lake, new_batch_id, retry_transient
from .models import CatalogItem, Roaster
from .ratelimit import (
    CHALLENGE_PAUSES,
    SHOPIFY_CONCURRENCY,
    SHOPIFY_HOSTED,
    SHOPIFY_HOSTED_CONCURRENCY,
    SHOPIFY_HOSTED_RPS,
    SHOPIFY_RPS,
    HostRateLimited,
    PlatformLimiter,
    RateLimited,
)

log = logging.getLogger(__name__)

INGESTABLE = {"pending", "active", "no_coffee", "no_catalog"}
CHUNK = 200  # roasters per written and published batch: a crash loses at most one chunk
DEFERRED_ROUNDS = 2  # after the main pass, rate-limited or timed-out roasters are retried this many times
# A deferred round's retries are spread over this many seconds (a Retry-After is typically 60), so parked stores
# don't all wake and ask at the same instant.
DEFERRED_SPREAD = 60.0
# A store deferred on a block (429, 430, 503, or a 500/502/504 with a long Retry-After) is asked again no sooner than
# its Retry-After or these many seconds after its failure (one per deferred round), whichever is longer, plus its place
# in the round's spread. Never later than http.MAX_STORE_WAIT (5 minutes): a store asking for longer is asked again
# then, in the next deferred round, and never scheduled past the run's deadline.
DEFERRED_BACKOFFS = (60.0, 120.0)
# A store that pauses us on a catalog page (shopify.PageBlocked) is asked for that same page again after each of
# these waits (at least its Retry-After, at most http.MAX_STORE_WAIT), without holding a worker meanwhile; the pages it
# already served are kept. A backoff that would end past the run's deadline parks the store at once.
# After the last one it is parked, with its progress, for `coffeedata crawl-retry`.
PAGE_BACKOFFS = (60.0, 120.0, 240.0)


def blocked(e: BaseException) -> bool:
    """The store (or the platform) refused with a block status: 429, 430 or 503, an edge's challenge (202), or the
    limiter's own refusal. The status may come wrapped (an HTTPStatusError cause) or bare (a FetchError from
    fetch_json or catalog_json)."""
    return challenged(e) or any(
        isinstance(c, RateLimited)
        or (isinstance(c, httpx.HTTPStatusError) and c.response.status_code in BLOCK_STATUSES)
        or (isinstance(c, FetchError) and c.status in BLOCK_STATUSES)
        for c in causes(e)
    )


def server_paused(e: BaseException) -> float | None:
    """How long a 500, 502 or 504 asked us to stay away, when it asked for longer than the client waits
    (http.server_pause, at most MAX_STORE_WAIT), on the catalog or on robots.txt. None for any other failure."""
    for c in causes(e):
        if isinstance(c, httpx.HTTPStatusError) and (wait := server_pause(c.response)) is not None:
            return wait
        if isinstance(c, RobotsUnavailable) and not c.challenge and c.status in SERVER_RETRY_STATUSES:
            return c.wait or 0.0
    return None


def deferrable(e: BaseException) -> bool:
    """A failure worth another try once the rest of the run is done: rate limiting (429, 430, 503, on any request,
    robots.txt included), a 500, 502 or 504 with a long Retry-After (server_paused) or a timeout. Never a refusal (401, 403: shopify.StoreBlocked; an edge's challenge, which
    answers every retry the same way: the 15:18 resume of 2026-11-02 asked 32 challenged stores again and got 32
    challenges), and never a page block, which ingest.run backs off itself."""
    if challenged(e) or any(isinstance(c, StoreBlocked | PageBlocked) for c in causes(e)):
        return False
    return (
        blocked(e)
        or server_paused(e) is not None
        or any(isinstance(c, httpx.TimeoutException) for c in causes(e))
    )


def block_wait(e: BaseException) -> float | None:
    """How long the store asked us to wait (its Retry-After, a 5xx's long one, or the limiter's pause for it), if it
    said: at most MAX_STORE_WAIT, however long it asked for."""
    for c in causes(e):
        if isinstance(c, HostRateLimited | RobotsUnavailable) and c.wait is not None:
            return store_wait(c.wait)
        if isinstance(c, httpx.HTTPStatusError) and c.response.status_code in BLOCK_STATUSES:
            asked = asked_wait(c.response)
            return None if asked is None else store_wait(asked)
        if isinstance(c, httpx.HTTPStatusError) and (wait := server_pause(c.response)) is not None:
            return wait
    return None


def parked_path(lake: Lake, run_date: str, roaster_id: str) -> Path:
    """Where a parked store's progress (its blocked page and the products before it) waits for crawl-retry.
    Outside every lake table's glob: dbt never reads it."""
    return lake.root / "parked" / f"run_date={run_date}" / f"{roaster_id}.json"


def save_parked(lake: Lake, run_date: str, roaster_id: str, progress: dict) -> None:
    p = parked_path(lake, run_date, roaster_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    # body_text is excluded from a CatalogItem's dump; the parked pages' descriptions are kept with them
    items = [i.model_dump(mode="json") | {"body_text": i.body_text} for i in progress["items"]]
    doc = {"page": progress["page"], "items": items}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc))
    tmp.replace(p)


def load_parked(lake: Lake, run_date: str) -> dict[str, dict]:
    """Every parked store of the run: roaster_id -> {"page", "items"}, ready to pass to run(resume=...)."""
    out = {}
    for p in sorted((lake.root / "parked" / f"run_date={run_date}").glob("*.json")):
        doc = json.loads(p.read_text())
        out[p.stem] = {"page": doc["page"], "items": [CatalogItem.model_validate(i) for i in doc["items"]]}
    return out


@dataclass
class Result:
    roaster: Roaster
    fetched_at: datetime
    items: list[CatalogItem] = field(default_factory=list)
    error: str | None = None
    # why it failed, as one token (http.failure_kind: dns, tls, connect_timeout, challenge_202, block_429...), written
    # in front of fetches.error as `[kind] ` by rows_for; None when the failure says none (or it didn't fail)
    kind: str | None = None
    stats: RequestStats = field(default_factory=RequestStats)
    duration_s: float | None = None
    deferrable: bool = False
    # a deferrable failure's Retry-After (block_wait): the store isn't asked again before it passes
    wait: float | None = None
    # failed on a block status (429, 430, 503), an edge's challenge (202) or the limiter's refusal
    blocked: bool = False
    unavailable: bool = False  # the store is closed, deactivated or password-protected (http.Unavailable)
    progress: dict | None = None  # blocked mid-catalog (shopify.PageBlocked): {"page", "items", "wait"}
    # not fetched: in flight in 2 dead attempts this week (crashguard); its fetches status is `crashed`
    quarantined: bool = False
    # ok, but the catalog was read only in part (http.PartialCatalog); fetches.partial
    partial: bool = False
    # why it was partial (PartialCatalog's message: how far it got): fetches.error on the partial ok row
    partial_reason: str | None = None
    # a partial paged catalog's place (PartialCatalog.page): {"page", "items"}, parked so a resume continues there
    resume_at: dict | None = None
    # the run's deadline stopped it (http.DeadlineReached among its causes): read in part, or with nothing read an
    # error. A partial for another reason (a WooCommerce count that differs from X-WP-Total, a failed product page
    # or sub-sitemap) isn't. These, and the stores the deadline left unstarted, parked or not retried, end a crawl
    # `deadline` (connectors.end_status)
    deadline: bool = False

    @property
    def status(self) -> str:
        """Its fetches status (lake.FETCH_STATUSES)."""
        if self.quarantined:
            return crashguard.CRASHED
        return "unavailable" if self.unavailable else "error" if self.error else "ok"


def stopped_by_deadline(e: BaseException) -> bool:
    """The run's deadline stopped this fetch: a DeadlineReached in its chain of causes. Every adapter raises
    PartialCatalog `from` the DeadlineReached (Squarespace through a second PartialCatalog), and one that reached it
    before reading a product lets it propagate as is."""
    return any(isinstance(c, DeadlineReached) for c in causes(e))


def recorded_kind(e: BaseException) -> str | None:
    """http.failure_kind for the stored row, never raising: recording why can't change what the crawler does (it is
    set after every flag that decides), and a chain it can't read is no kind (None), not a failed store."""
    try:
        return failure_kind(e)
    except Exception:  # noqa: BLE001 - a label, never worth a store's fetch
        log.warning("failure_kind couldn't read %s", type(e).__name__, exc_info=True)
        return None


def ingest_one(
    client: PoliteClient,
    roaster: Roaster,
    resume: dict | None = None,
    known_products: int | None = None,
    identity: Identity | None = None,
) -> Result:
    """identity: the ids its products were stored under by the generic adapter (legacy_identity), which they keep
    when the store is read from /products.json instead (shopify.parse_product)."""
    res = Result(roaster, datetime.now(UTC).replace(microsecond=0))
    start = time.monotonic()
    with client.track() as res.stats:
        try:
            res.items = list(
                {
                    i.product_id: i
                    for i in fetch_catalog(client, roaster, resume, known_products, **_ids(identity))
                }.values()
            )  # feeds repeat items
        except PartialCatalog as e:
            res.deadline = stopped_by_deadline(e)
            if e.items:  # what it read, marked partial: dbt keeps the rest listed instead of delisting it
                res.items = list({i.product_id: i for i in e.items}.values())
                res.partial = True
                res.partial_reason = f"partial: {e}"[:300]
                if e.page is not None:
                    res.resume_at = {"page": e.page, "items": res.items}
            else:  # nothing read: an error, never an empty catalog
                res.error = f"{type(e.__cause__ or e).__name__}: {e}"[:300]
                res.kind = recorded_kind(e)
        except PageBlocked as e:
            res.error = f"{type(e).__name__}: {e}"[:300]
            res.items = []  # never a partial catalog in the lake: the pages so far wait in `progress`
            res.blocked = True
            res.progress = {"page": e.page, "items": e.items, "wait": e.wait, "host": e.host}
            res.kind = recorded_kind(e)  # last: recording only
        except Exception as e:  # noqa: BLE001 - any failure is this roaster's error, never the run's
            res.error = f"{type(e).__name__}: {e}"[:300]
            res.items = []
            res.deferrable = deferrable(e)
            res.wait = block_wait(e) if res.deferrable else None
            res.blocked = blocked(e)
            res.unavailable = any(isinstance(c, Unavailable) for c in causes(e))
            res.deadline = stopped_by_deadline(e)
            res.kind = recorded_kind(e)  # last: recording only
    res.duration_s = round(time.monotonic() - start, 3)
    return res


def _ids(identity: Identity | None) -> dict:
    """identity as a keyword argument, only when there is one (a store the generic adapter never read passes none)."""
    return {"identity": identity} if identity else {}


def _attempt(
    client: PoliteClient,
    roaster: Roaster,
    resume: dict | None,
    known: int | None,
    guard: crashguard.Guard | None = None,
    last: bool = False,
    identity: Identity | None = None,
) -> Result:
    """One roaster's fetch, in a worker. Its in-flight marker (guard) is written when the worker starts it, not when
    it is queued (every roaster is queued at once), and removed when it returns: only the fetches actually running
    when the process dies are left marked. last: the store's last try in this pass (PoliteClient.last_try)."""
    if guard is not None:
        guard.start(roaster.roaster_id)
    try:
        with client.last_try(last):
            if resume is None and known is None and not identity:
                res = ingest_one(client, roaster)
            else:
                res = ingest_one(client, roaster, resume, known, **_ids(identity))
    except Exception:  # contained by run(): the fetch returned, with an error
        if guard is not None:
            guard.end(roaster.roaster_id)
        raise
    # A BaseException (SystemExit, an interpreter-level kill) leaves the marker, as an OOM kill or segfault does.
    if guard is not None:
        guard.end(roaster.roaster_id)
    return res


def known_products(lake: Lake) -> dict[str, int]:
    """Each roaster's product count at its latest complete ok fetch with products: lets a Shopify short page end a
    catalog that has reached its known size, and never one known to be bigger. A partial fetch (a catalog read only
    in part) is never the known size."""
    q = f"""select roaster_id, arg_max(products, fetched_at) from {lake.scan("fetches")}
            where status = 'ok' and products > 0 and not coalesce(partial, false) and roaster_id is not null
            group by 1"""
    return dict(retry_transient(lambda: lake.connect().execute(q).fetchall()))


def products_json_known(lake: Lake, roaster_ids: set[str]) -> set[str]:
    """Of roaster_ids, those whose latest complete ok fetch with products (known_products' fetch) read /products.json:
    the Shopify adapter's own path (not its pages, catalog_route `pages: ...`), or a generic store's Shopify sitemap
    route. Only such a count may let a short /products.json page end the catalog (shopify.SHORT_PAGE_ENDS): a count
    from a store's pages (the generic adapter) can be short of its catalog (pages without JSON-LD, products sharing
    one JSON-LD id), and a short page would then end a catalog that has more behind it, which would be stored as
    complete. Unreadable (a lake whose fetches have no catalog_route yet): none, so those stores page to the end."""
    if not roaster_ids:
        return set()
    q = f"""select roaster_id from (
                select roaster_id, arg_max(
                    (adapter = 'shopify' and coalesce(catalog_route, '') not like 'pages:%')
                    or coalesce(catalog_route, '') like 'shopify /products.json%', fetched_at) as products_json
                from {lake.scan("fetches")}
                where status = 'ok' and products > 0 and not coalesce(partial, false)
                  and roaster_id in (select unnest(?))
                group by 1)
            where products_json"""
    try:
        rows = retry_transient(lambda: lake.connect().execute(q, [sorted(roaster_ids)]).fetchall())
    except Exception as e:  # noqa: BLE001 - fail safe: without a count the catalog is read to its empty page
        log.warning("which stores' known size is from /products.json not read (%s): they page to the end", e)
        return set()
    return {r for (r,) in rows}


def legacy_identity(lake: Lake, roaster_ids: set[str]) -> dict[str, Identity]:
    """For each of roaster_ids, the ids the generic adapter stored its products under, by handle
    (shopify.identity_key): the product id of its latest generic row for that handle, whether that row's variant
    ids were positions only, and how many variants it stored (shopify.Legacy). A store first read page by page and now from /products.json (platform
    `shopify?`, or a Shopify sitemap index) keeps them, so moving it changes no coffee_id and breaks no price series.

    Only generic rows count, and all of them (no time window): rows written after the move carry the same ids, and a
    product first seen after it keeps Shopify's own. One product id is never given to two handles: the handle of its
    latest row has it. Ties on fetched_at break by product id and handle, so the answer doesn't depend on read order."""
    if not roaster_ids:
        return {}
    q = f"""with g as (
                select roaster_id, handle, product_id, fetched_at,
                       [v.variant_id for v in variants] = [x::varchar for x in range(len(variants))] as by_position,
                       len(variants) as n_variants
                from {lake.scan("snapshots")}
                where platform = 'generic' and roaster_id in (select unnest(?)) and handle is not null
                  and product_id is not null),
            h as (select * from g qualify row_number() over (
                      partition by roaster_id, lower(handle) order by fetched_at desc, product_id, handle) = 1)
            select roaster_id, handle, product_id, by_position, n_variants from h qualify row_number() over (
                partition by roaster_id, product_id order by fetched_at desc, handle) = 1
            order by all"""
    rows = retry_transient(lambda: lake.connect().execute(q, [sorted(roaster_ids)]).fetchall())
    out: dict[str, Identity] = {}
    for rid, handle, pid, positional, n_variants in rows:
        out.setdefault(rid, {}).setdefault(identity_key(handle), Legacy(pid, bool(positional), n_variants))
    return out


# A store whose fetch ended partial (an ok fetch marked partial, no complete one) in each of this many run dates in a
# row, this one included, is warned about: a catalog too big for one window, or a store whose count never matches.
PARTIAL_WEEKS = 2


def partial_every_week(
    lake: Lake, run_date: str, roaster_ids: set[str], weeks: int = PARTIAL_WEEKS
) -> list[str]:
    """The roasters of roaster_ids that ended partial in each of their last `weeks` run dates, this one included:
    each of those weeks has an ok fetch marked partial and no complete ok fetch."""
    if not roaster_ids:
        return []
    q = f"""with w as (
                select roaster_id, run_date,
                       bool_or(status = 'ok' and coalesce(partial, false)) as part,
                       bool_or(status = 'ok' and not coalesce(partial, false)) as whole
                from {lake.scan("fetches")} where roaster_id is not null and run_date <= ? group by 1, 2),
            ranked as (select *, row_number() over (partition by roaster_id order by run_date desc) as rn from w)
            select roaster_id from ranked where rn <= ? group by 1
            having count(*) = ? and bool_and(part and not whole) and max(run_date) = ?"""
    d = date.fromisoformat(run_date)
    rows = retry_transient(lambda: lake.connect().execute(q, [d, weeks, weeks, d]).fetchall())
    return sorted(r[0] for r in rows if r[0] in roaster_ids)


def blocked_hosts(lake: Lake, run_date: str) -> set[str]:
    """The hosts that answered a block (fetches.blocks) earlier in this run: an earlier job, attempt or pass of the
    same run_date. Another block from one is a repeat, never that store's first block in the run."""
    q = f"""select distinct b.host from (select unnest(blocks) as b from {lake.scan("fetches")} where run_date = ?)
            where b.host is not null"""
    rows = retry_transient(lambda: lake.connect().execute(q, [date.fromisoformat(run_date)]).fetchall())
    return {r[0] for r in rows}


# The newest robots.txt each host answered with (a `live` record in fetches.robots or probes.robots), for
# http.PoliteClient's fallback when the live file is unreachable. Only answers about the rules are stored (a 2xx, a
# 401/403, another 4xx but a block), so whichever is newest is the store's latest word. A 2xx record without its body
# (every fetch but the one that read the file live records it so) is never a copy: read as one, it would allow
# everything. Two answers at the same second: the most restrictive wins (401/403, then a 2xx file, then another 4xx),
# so a 403 is never undercut by a 200. Only rows from runs since `since` are read (a copy older than
# http.ROBOTS_COPY_MAX_AGE_S is never used, and the client checks the age itself), each host's newest one kept.
ROBOTS_COPIES_SQL = """
with copies as (
    select unnest(robots) as r from {fetches} where robots is not null and run_date >= ?
    union all
    select unnest(robots) as r from {probes} where robots is not null and run_date >= ?
)
select r.host as host, r.fetched_at as fetched_at, r.status as status, r.body as body
from copies
where r.source = 'live' and r.host is not null and r.fetched_at is not null and r.status is not null
  and (r.status not between 200 and 299 or r.body is not null)
qualify row_number() over (
    partition by r.host
    order by r.fetched_at desc,
             case when r.status in (401, 403) then 0 when r.status between 200 and 299 then 1 else 2 end,
             r.status, r.body
) = 1
"""
# Days of rows robots_copies reads: one more than the copy's age limit (30 days), as run dates are Mondays.
ROBOTS_COPY_WINDOW_DAYS = 31


def robots_copies(lake: Lake, run_date: str | date | None = None) -> dict[str, dict]:
    """host -> its newest stored robots.txt ({fetched_at, status, body}), from the runs of the last
    ROBOTS_COPY_WINDOW_DAYS before `run_date` (default today). None stored yet, or unreadable (a lake from before raw
    1.7.0 has no robots column at all): {} and the client behaves as it always did: no copy, no crawl."""
    day = date.today() if run_date is None else date.fromisoformat(str(run_date))
    since = day - timedelta(days=ROBOTS_COPY_WINDOW_DAYS)
    try:
        con = lake.connect()
        rows = con.execute(
            ROBOTS_COPIES_SQL.format(fetches=lake.scan("fetches"), probes=lake.scan("probes")), [since, since]
        ).fetchall()
    except Exception as e:  # noqa: BLE001 - fail closed: without copies nothing is fetched past an unreachable file
        log.warning(
            "robots.txt copies not read (%s): an unreachable robots.txt stops its store, as before", e
        )
        return {}
    return {h: {"fetched_at": t, "status": s, "body": b} for h, t, s, b in rows}


def sample_key(roaster_id: str) -> str:
    """Stable order for --sample: unaffected by roasters being added, shared by probe and ingest."""
    return hashlib.sha1(roaster_id.encode()).hexdigest()


def select(
    lake: Lake, run_date: str, only: str | None = None, sample: int | None = None, retry_failed: bool = False
) -> list[Roaster]:
    return [s.roaster for s in select_states(lake, run_date, only, sample, retry_failed)[0]]


def select_states(
    lake: Lake, run_date: str, only: str | None = None, sample: int | None = None, retry_failed: bool = False,
    test: bool = False,
) -> tuple[list[registry.RoasterState], str]:  # fmt: skip
    """`select`, with each roaster's status now and the run's mode (full, sample, only or retry_failed): what the
    run manifest records. A roaster whose crawl flag the published snapshot turns off is skipped, `only` included,
    except by a test crawl (`test`: the admin's live check, which never counts as the week's crawl)."""
    mode = "only" if only else "retry_failed" if retry_failed else "sample" if sample else "full"
    doc = registry.read_served(lake)  # once: the registry's flags and the crawl flags
    states = registry.current(lake, doc=doc)
    listed = {s.roaster.roaster_id for s in states}
    if not test and (off := crawl_off(lake, doc)):
        states = [s for s in states if s.roaster.roaster_id not in off]
    if only:
        # One domain, or several joined by commas (the admin's Pull now). Never an alias: its store is crawled under
        # its canonical id (registry.RoasterState.canonical_roaster_id), and a second read would only add a copy.
        ids = set(only.split(","))
        found = [s for s in states if s.roaster.roaster_id in ids]
        if missing := ids - listed:  # a place of the source list, flagged, not yet in a published registry
            found += [
                s
                for s in registry.current(lake, also=sorted(missing), doc=doc)
                if s.roaster.roaster_id in missing
            ]
        for s in found:
            if s.status == "alias":
                log.warning(
                    "%s is an alias of %s (the same store): not crawled",
                    s.roaster.roaster_id,
                    s.canonical_roaster_id,
                )
        return [s for s in found if s.status != "alias"], mode
    done, tried = retry_transient(_done_and_tried, lake, run_date)
    # Draw a sample from a population that doesn't change as the run progresses, so re-running the same
    # command picks the same roasters (and then skips the ones already done).
    pool = sorted((s for s in states if _in_pool(s)), key=lambda s: s.roaster.roaster_id)
    if sample:  # a hash order is stable as roasters are added, so weekly samples keep the same roasters
        pool = sorted(pool, key=lambda s: sample_key(s.roaster.roaster_id))[:sample]
    todo = [s for s in pool if crawlable(s, tried) and s.roaster.roaster_id not in done]
    if retry_failed:
        todo = [s for s in todo if s.roaster.roaster_id in tried]
    return todo, mode


def crawl_off(lake: Lake, doc: object = registry.UNREAD) -> set[str]:
    """The roasters the published snapshot (the served build's) turns the crawl flag off for. A lake with nothing
    served, or a snapshot that can't be read, turns none off: the flag is the owner's choice to stop asking a store,
    and a failed read must never stop the week's crawl (the build, which applies decisions, fails closed instead)."""
    from . import decisions

    if doc is not registry.UNREAD:
        return set() if doc is False else decisions.crawl_off(doc)  # type: ignore[arg-type]
    try:
        return decisions.crawl_off(decisions.served_doc(lake))
    except Exception as e:  # noqa: BLE001 - a read failure crawls everyone, as before the flag
        logging.warning("crawl flags not read (%s): crawling every roaster", type(e).__name__)
        return set()


def _in_pool(s: registry.RoasterState) -> bool:
    """A roaster a crawl may ask at all: it has a platform, hasn't opted out and isn't an alias (another roaster_id
    serves its store), even when it was already tried this run."""
    return bool(s.roaster.platform) and s.status not in ("opted_out", "alias")


def crawlable(s: registry.RoasterState, tried: set[str] | frozenset[str]) -> bool:
    """select_states' status rules for one roaster: in the pool (a platform, not opted out, not an alias), and ingestable now or
    already tried this run (`tried`). The fetch-health check's re-fetches (fetchhealth.repull_states) apply the same
    rules, so a roaster that opted out after the check is never fetched again."""
    return _in_pool(s) and (s.status in INGESTABLE or s.roaster.roaster_id in tried)


def _done_and_tried(lake: Lake, run_date: str) -> tuple[set[str], set[str]]:
    """This run's roasters done (fetched whole; found closed: unavailable, so asking again won't help until next week;
    or quarantined after crashing two attempts: crashed) and tried at all. A partial fetch isn't done: a resume slot
    or a later pass reads the whole catalog again (dbt prefers a complete batch of the week over a partial one)."""
    con = lake.connect()
    q = f"select distinct roaster_id from {lake.scan('fetches')} where run_date = ?"
    d = [date.fromisoformat(run_date)]
    done_q = " and status in ('ok', 'unavailable', 'crashed') and not coalesce(partial, false)"
    done = {r[0] for r in con.execute(q + done_q, d).fetchall()}
    tried = {r[0] for r in con.execute(q, d).fetchall()}
    return done, tried


def _known_bodies(lake: Lake) -> set[str]:
    """Every body_hash the lake already holds: a description is written once, at its first sighting."""
    q = f"select distinct body_hash from {lake.scan('bodies')}"
    return {r[0] for r in lake.connect().execute(q).fetchall()}


def select_parked(
    lake: Lake, run_date: str, adapter: str | None = None, test: bool = False
) -> tuple[list[registry.RoasterState], dict[str, dict]]:
    """crawl-retry's work: the run's parked stores still without an ok fetch (of `adapter`'s roasters, when given:
    the parked folder is shared by every connector's partition), and their progress. A store whose crawl flag the
    published snapshot turns off is left parked, unless `test` (a test crawl), as select_states does; one that has
    since opted out or become an alias (a probe resolved it to another roaster's store) is not resumed (_in_pool)."""
    resume = load_parked(lake, run_date)
    done, _ = retry_transient(_done_and_tried, lake, run_date)  # crawl-retry's first lake read: retried
    off = set() if test else crawl_off(lake)
    states = [
        s
        for s in registry.current(lake)
        if s.roaster.roaster_id in resume.keys() - done - off
        and (adapter is None or s.roaster.adapter == adapter)
        and _in_pool(s)
    ]
    return states, {s.roaster.roaster_id: resume[s.roaster.roaster_id] for s in states}


def manifest_rows(
    roasters: list[Roaster],
    run_date: date,
    manifest_id: str,
    statuses: dict[str, str] | None = None,
    mode: str | None = None,
    code_version: str | None = None,
) -> list[dict]:
    started = datetime.now(UTC).replace(microsecond=0)
    return [
        {
            "run_date": run_date,
            "manifest_id": manifest_id,
            "started_at": started,
            "roaster_id": r.roaster_id,
            "status": (statuses or {}).get(r.roaster_id),
            "platform": r.platform,
            "adapter": r.adapter,
            "mode": mode,
            "code_version": code_version,
        }
        for r in roasters
    ]


def stored_error(res: Result) -> str | None:
    """fetches.error for a result: a failure's message, led by its kind (`[tls] FetchError: ...`) when it has one,
    so a query can count failures by kind (regexp_extract(error, '^\\[([a-z0-9_]+)\\] ', 1)); a partial ok fetch's
    reason; else None. At most 300 characters, as before."""
    if res.error:
        return (f"[{res.kind}] {res.error}" if res.kind and res.status == "error" else res.error)[:300]
    return res.partial_reason if res.status == "ok" else None


def rows_for(
    results: list[Result],
    run_date: date,
    batch_id: str,
    known_bodies: set[str],
    code_version: str | None = None,
) -> dict[str, list[dict]]:
    """The raw rows for a chunk of results (the raw contract: snapshots, fetches, bodies). The crawl-time
    judgements the schema still has columns for (fetches.coffees, snapshots.is_coffee) stay null: the build
    derives them."""
    snaps, fetches, bodies = [], [], []
    for res in results:
        r = res.roaster
        fetches.append(
            {
                "run_date": run_date,
                "batch_id": batch_id,
                "fetched_at": res.fetched_at,
                "roaster_id": r.roaster_id,
                "adapter": r.adapter,
                "status": res.status,
                # a partial ok fetch says why (how far it got), so the lake shows where a catalog stopped; a failed
                # one starts with why, as one token (`[dns] `, `[challenge_202] `: Result.kind), so it can be counted
                "error": stored_error(res),
                "products": len(res.items),
                "coffees": None,
                "pages": res.stats.pages,
                "requests": res.stats.requests,
                "http_statuses": [
                    {"status": s, "responses": n} for s, n in sorted(res.stats.statuses.items())
                ],
                "retries": res.stats.retries,
                "rate_limited": res.stats.rate_limited,
                "duration_s": res.duration_s,
                "code_version": code_version,
                "blocks": res.stats.blocks or None,
                # an ok fetch that read only part of the catalog (stopped at the run's deadline); else complete
                "partial": res.partial if res.status == "ok" else None,
                "crawl_delays": res.stats.crawl_delays or None,
                "transport_errors": res.stats.transport_errors or None,
                "robots": res.stats.robots or None,
                "catalog_route": res.stats.route,
            }
        )
        for it in res.items:
            d = it.model_dump()
            snaps.append(
                d
                | {
                    "run_date": run_date,
                    "batch_id": batch_id,
                    "fetched_at": res.fetched_at,
                    "is_coffee": None,
                }
            )
            if it.body_hash and it.body_hash not in known_bodies:
                known_bodies.add(it.body_hash)
                bodies.append(
                    {"body_hash": it.body_hash, "body_text": it.body_text, "first_seen_run": run_date}
                )
    return {"snapshots": snaps, "fetches": fetches, "bodies": bodies}


def run(
    lake: Lake,
    todo: Sequence[Roaster | registry.RoasterState],
    run_date: str,
    workers: int = 32,
    mode: str | None = None,
    shopify_rps: float = SHOPIFY_RPS,
    per_host: bool = True,
    client_kw: dict | None = None,
    deadline_s: float | None = None,
    resume: dict[str, dict] | None = None,
    platform_rps: dict[str, float] | None = None,
    guard: crashguard.Guard | None = None,
    suspects: set[str] | frozenset[str] = frozenset(),
    quarantine: dict[str, str] | None = None,
    refetch: set[str] | frozenset[str] = frozenset(),
    challenge_pauses: dict[str, float] | None = None,
) -> dict:
    """Fetch the `todo` roasters for the run. Each one's status (when given as a RoasterState) and `mode` (full, sample,
    only or retry_failed, as select_states returns it) go in the run manifest, which is written, and published to
    a remote lake, before the first request. Only a 'full' manifest is the run's expected set (run_completeness);
    without a mode it is recorded as null, which only adds to that set. resume: parked stores' progress
    (load_parked), so crawl-retry continues each from its blocked page. deadline_s: seconds from now after which no
    new attempt is started (a roaster never tried is left without a fetches row, for a resume to pick up) and no
    request is sent: a catalog still being read stops there and is stored as partial (fetches.partial), never as the
    whole catalog.
    refetch: the fetch-health check's re-fetches, fetched without a known product count (a whole catalog).
    challenge_pauses: platform -> how long its limiter stops every request on an edge's challenge (0: never), by
    default ratelimit.CHALLENGE_PAUSES (Shopify's and the Shopify-hosted stores'); connectors pass their own
    (Connector.challenge_pause), and the Shopify-hosted limiter keeps its pause unless one names it.

    The poison-pill guard (crashguard, from connectors.crawl): guard records each roaster in flight; suspects are
    fetched one at a time, beside the other workers; quarantine (roaster -> error) gets a `crashed` fetches row,
    written before the first request, instead of a fetch. An exception from one roaster's fetch is that roaster's
    error, never the run's."""
    deadline = None if deadline_s is None else time.monotonic() + deadline_s
    skipped = 0
    statuses = {r.roaster.roaster_id: r.status for r in todo if isinstance(r, registry.RoasterState)}
    roasters = [r.roaster if isinstance(r, registry.RoasterState) else r for r in todo]
    rd = date.fromisoformat(run_date)
    version = lineage.code_version()
    manifest = new_batch_id()
    lake.write_partition(
        "run_manifests", run_date, manifest, manifest_rows(roasters, rd, manifest, statuses, mode, version)
    )
    lake.publish(f"ingest {run_date} manifest {manifest}")  # kept even if the job dies before its first chunk
    quarantine = {
        rid: why for rid, why in (quarantine or {}).items() if rid in {r.roaster_id for r in roasters}
    }
    held_out = [Result(r, datetime.now(UTC).replace(microsecond=0), error=quarantine[r.roaster_id][:300],
                       quarantined=True) for r in roasters if r.roaster_id in quarantine]  # fmt: skip
    # suspects first, so the lane starts on them at once
    queue_all = sorted(
        (r for r in roasters if r.roaster_id not in quarantine), key=lambda r: r.roaster_id not in suspects
    )
    known_bodies = retry_transient(_known_bodies, lake)  # the widest scan a crawl makes: retried
    # A re-fetch (refetch: the fetch-health check listed it as empty or suspect) reads its whole catalog, to the
    # empty page: its latest complete ok fetch is the very fetch that came back short, and a suspect's short count
    # as the known size would let a short page end the re-fetch at the same truncation.
    known = {k: v for k, v in known_products(lake).items() if k not in refetch}
    # Stores the generic adapter may have read before that can be read from /products.json now (platform `shopify?`,
    # crawled by the Shopify job; or a generic store whose sitemap index is Shopify's): their products keep the ids
    # they were stored under (legacy_identity). A store the registry knows as `shopify` was never read page by page.
    moved = {
        r.roaster_id for r in roasters if r.platform != "shopify" and r.adapter in ("shopify", "generic")
    }
    identity = legacy_identity(lake, moved)
    # Their known size counts only when it was read from /products.json too (products_json_known).
    from_json = products_json_known(lake, moved & known.keys())
    known = {k: v for k, v in known.items() if k not in moved or k in from_json}
    stats: Counter = Counter()
    by_adapter: dict[str, Counter] = {}
    failures: list[str] = []
    # A first contact is a store's first attempt in the run date, not in this process: a store an earlier pass of
    # the same run_date already tried (the main pass a resume slot follows, or the crawl a crawl-retry resumes) is
    # never a first contact again, so a resume's refusers don't count twice towards egress-check.
    first_seen: set[str] = set(retry_transient(_done_and_tried, lake, run_date)[1])
    by_ip: dict[str, Counter] = {}

    def flush(chunk: list[Result]) -> None:
        batch = new_batch_id()
        for table, rows in rows_for(chunk, rd, batch, known_bodies, version).items():
            lake.write_partition(table, run_date, batch, rows)
        # Checkpoint: a remote lake gets each chunk as it's done, so a crash or timeout loses at most one
        # chunk, and re-running the week skips the roasters already fetched.
        lake.publish(f"ingest {run_date} batch {batch}")
        for res in chunk:
            a = by_adapter.setdefault(res.roaster.adapter, Counter())
            a["roasters"] += 1
            a["errors"] += bool(res.error) and not res.quarantined  # a quarantined one has its own count
            a["with_products"] += bool(res.items)
            a["partial"] += res.partial
            if res.quarantined:  # never asked: no request, no first contact
                a["quarantined"] += 1
                failures.append(f"{res.roaster.roaster_id}: {res.error}")
                continue
            stats["products"] += len(res.items)
            stats["partial"] += res.partial
            stats["stopped_deadline"] += res.deadline
            stats["requests"] += res.stats.requests
            stats["http_429"] += res.stats.statuses.get(429, 0)
            stats["http_430"] += res.stats.statuses.get(430, 0)
            if res.roaster.roaster_id not in first_seen:  # its first attempt this run: a first contact
                first_seen.add(res.roaster.roaster_id)
                stats["first_contacts"] += 1
                refused = bool(res.error and res.blocked and not res.stats.pages)
                stats["first_refused"] += refused
                # per egress IP: the IP its first block left from, else the one in use now
                ip = next((b["egress_ip"] for b in res.stats.blocks if b["egress_ip"]), None) or egress_ip()
                by_ip.setdefault(ip or "unknown", Counter()).update(stores=1, refused=int(refused))
            if res.error:
                failures.append(f"{res.roaster.roaster_id}: {res.error}")
            log.info(
                "%-36s %-13s products=%-4d %s",
                res.roaster.roaster_id,
                res.roaster.adapter,
                len(res.items),
                res.error or res.partial_reason or "",
            )

    # Every roaster is queued at once and results are written as they finish, so a slow site or a publish
    # never leaves the other workers idle.
    # Shopify limits by client IP across all its stores, so its stores share one request budget. Any other platform
    # with a shared budget (a connector's config: connectors.Connector.rps) gets its own, set up the same way.
    # the stored robots.txt copies an unreachable robots.txt may fall back to (http.ROBOTS_COPY_MAX_AGE_S)
    copies = robots_copies(lake, run_date)
    # Shopify storefronts the generic adapter reads (adapters.generic) share their own budget (SHOPIFY_HOSTED).
    rates = {"shopify": shopify_rps, SHOPIFY_HOSTED: SHOPIFY_HOSTED_RPS} | {
        k: v for k, v in (platform_rps or {}).items() if k not in ("shopify", SHOPIFY_HOSTED)
    }
    concurrency = {SHOPIFY_HOSTED: SHOPIFY_HOSTED_CONCURRENCY}
    # Shopify's edge challenging a Shopify-hosted store refuses the job's IP, as it does the Shopify job's: that
    # limiter pauses in every job, whatever pauses a connector names for its own platform.
    pauses = {SHOPIFY_HOSTED: CHALLENGE_PAUSES[SHOPIFY_HOSTED]} | (
        CHALLENGE_PAUSES if challenge_pauses is None else challenge_pauses
    )
    limiters = {
        name: PlatformLimiter(
            name,
            rate=rps,
            max_concurrent=concurrency.get(name, SHOPIFY_CONCURRENCY),
            per_host=per_host,
            challenge_pause=pauses.get(name, 0.0),
        )
        for name, rps in rates.items()
    }
    shopify = limiters["shopify"]
    # Only a store's first block in a run counts towards a platform-wide pause: a retry pass asks only stores that
    # already failed, and a store that blocked in an earlier job of this run (a resume, crawl-retry) is a repeat.
    blocked_before = blocked_hosts(lake, run_date)
    for limiter in limiters.values():
        limiter.count_bursts = mode != "retry_failed"
        limiter.ever_blocked |= blocked_before
    if held_out:
        flush(held_out)
    deferred: dict[str, int] = {}
    not_before: dict[str, float] = {}  # parked roaster -> when its Retry-After (or a backoff) has passed
    retried_ok: dict[str, bool] = {}  # parked roaster -> whether its latest deferred attempt succeeded
    # Roasters that have answered every attempt this run with a block and never served a catalog page.
    refusing: dict[str, int] = {}  # roaster -> attempts so far
    with (
        # the deadline also stops a catalog still being read: no request is sent after it, and no host's Crawl-delay
        # is waited out past it (http.DeadlineReached); what was read is stored as a partial fetch. It is the run's
        # own deadline, as it stands now: the client stops at the same moment, not deadline_s after this point (the
        # manifest publish and the lake reads above came first)
        PoliteClient(
            limiters=limiters,
            robots_copies=copies,
            **({"deadline_s": None if deadline is None else deadline - time.monotonic()} | (client_kw or {})),
        ) as client,
        ThreadPoolExecutor(workers) as ex,
    ):
        # A failure is written like any other result, in the chunk it finishes in, and every chunk of a round
        # is written before the next round starts: a parked roaster's error row is in the lake before it is
        # retried, so a run that dies during the deferred rounds still shows it attempted (run_is_complete).
        # Its retry is another fetches row; the run counts it ok if any attempt was (int_roaster_runs).
        rounds = DEFERRED_ROUNDS + 1 if per_host else 1
        progress: dict[str, dict] = {k: v | {"backoffs": 0} for k, v in (resume or {}).items()}
        page_stats: Counter = Counter()
        queue = queue_all
        futures: dict = {}  # future -> its roaster
        done: list[Result] = []
        running: set = set()

        def stop_at_deadline(r: Roaster) -> None:
            """r is not started: the deadline passed first. One waiting out a page backoff is parked with its pages
            (crawl-retry resumes it); one never started is left without a fetches row."""
            nonlocal skipped
            p = progress.get(r.roaster_id)
            if p and p.get("backoffs"):
                save_parked(lake, run_date, r.roaster_id, p)
                page_stats["parked"] += 1
                page_stats["parked_at_deadline"] += 1
            else:
                skipped += 1

        def launch(r: Roaster) -> None:
            nonlocal done
            if any(d.roaster.roaster_id == r.roaster_id for d in done):
                # its blocked try's error row goes to the lake before the retry, so a job that dies
                # meanwhile still shows the store attempted (run_is_complete)
                flush(done)
                done = []
            p = progress.get(r.roaster_id)
            resume_at = p and {"page": p["page"], "items": p["items"]}
            last = round_ == rounds - 1
            fut = ex.submit(
                _attempt,
                client,
                r,
                resume_at,
                known.get(r.roaster_id),
                guard,
                last,
                identity.get(r.roaster_id),
            )
            futures[fut] = r
            running.add(fut)

        for round_ in range(rounds):
            if round_:
                for limiter in limiters.values():
                    limiter.defer = False  # nothing left to overtake: wait out a store's pause in the worker
                deferred[f"round_{round_}"] = len(queue)
            t0, spread = time.monotonic(), DEFERRED_SPREAD if round_ else 0.0
            # (start time, order, roaster): a store is submitted when its time comes, so neither a deferred round's
            # spread nor a page backoff holds a worker while it waits.
            pending = [
                (max(t0, not_before.get(r.roaster_id, 0.0)) + spread * i / len(queue), i, r)
                for i, r in enumerate(queue)
            ]
            heapq.heapify(pending)
            order = len(pending)
            running = set()
            parked: list[Roaster] = []
            done = []
            lane: str | None = None  # the suspect being fetched; the others wait in `held`
            held: deque[Roaster] = deque()
            while pending or running:
                now = time.monotonic()
                if deadline is not None and now >= deadline and pending:
                    # Past the deadline nothing new starts: neither a store due later nor a suspect still waiting
                    # for the lane (one held while in a page backoff keeps its pages too).
                    for _, _, r in pending:
                        stop_at_deadline(r)
                    pending = []
                    for r in held:
                        stop_at_deadline(r)
                    held.clear()
                while pending and pending[0][0] <= now:
                    r = heapq.heappop(pending)[2]
                    if r.roaster_id in suspects:
                        if lane is not None:
                            held.append(r)
                            continue
                        lane = r.roaster_id
                    launch(r)
                timeout = max(0.0, pending[0][0] - now) if pending else None
                # wake at the deadline, not after a long backoff
                if timeout is not None and deadline is not None:
                    timeout = min(timeout, max(0.0, deadline - now))
                if not running:
                    time.sleep(timeout or 0.0)
                    continue
                finished, running = wait_any(running, timeout=timeout, return_when=FIRST_COMPLETED)
                for fut in finished:
                    r = futures.pop(fut)
                    try:
                        res = fut.result()
                    except Exception as e:  # noqa: BLE001 - one roaster's failure, never the run's
                        log.exception("%s: its fetch raised", r.roaster_id)
                        res = Result(
                            r,
                            datetime.now(UTC).replace(microsecond=0),
                            error=f"{type(e).__name__}: {e}"[:300],
                        )
                    rid = res.roaster.roaster_id
                    if rid == lane:
                        lane = None
                        if held and (deadline is None or time.monotonic() < deadline):
                            lane = held[0].roaster_id
                            launch(held.popleft())
                    if round_:
                        retried_ok[rid] = not res.error
                    if res.error and res.blocked and not res.stats.pages and (not round_ or rid in refusing):
                        refusing[rid] = refusing.get(rid, 0) + 1
                    else:
                        refusing.pop(rid, None)
                    if res.progress is not None:  # blocked on a page: back off, then that page again
                        p = progress.setdefault(rid, {"backoffs": 0})
                        p |= {k: res.progress[k] for k in ("page", "items", "host")}
                        n = min(p["backoffs"], len(PAGE_BACKOFFS) - 1)
                        wait = min(MAX_STORE_WAIT, max(res.progress["wait"] or 0.0, PAGE_BACKOFFS[n]))
                        due = time.monotonic() + wait
                        past_deadline = deadline is not None and due >= deadline
                        if p["backoffs"] < len(PAGE_BACKOFFS) and not past_deadline:
                            p["backoffs"] += 1
                            page_stats["backoffs"] += 1
                            res.error = (
                                f"backoff {p['backoffs']} of {len(PAGE_BACKOFFS)} ({wait:.0f}s, then page "
                                f"{p['page']} again): {res.error}"
                            )[:300]
                            for limiter in limiters.values():  # its page backoff is its own pause
                                limiter.quiet_hosts.add(res.progress["host"])
                            heapq.heappush(pending, (due, order, res.roaster))
                            order += 1
                        else:  # backoffs spent, or the next one would end past the deadline: parked now
                            save_parked(lake, run_date, rid, p)
                            page_stats["parked"] += 1
                            never = p["page"] == 1 and not p["items"]
                            why = f"still blocked after {len(PAGE_BACKOFFS)} backoffs"
                            if p["backoffs"] < len(PAGE_BACKOFFS):
                                page_stats["parked_at_deadline"] += 1
                                why = f"blocked; its {wait:.0f}s backoff would end past the deadline"
                            res.error = (
                                f"{'refused' if never else 'parked'}: page {p['page']} {why}; crawl-retry resumes "
                                f"it; last {res.error}"
                            )[:300]
                            if never:
                                page_stats["parked_never_served"] += 1
                    else:
                        if not res.error:
                            quiet = progress.pop(rid, {}).get("host", "")
                            for limiter in limiters.values():
                                limiter.quiet_hosts.discard(quiet)
                            if res.resume_at is not None:
                                # partial (the deadline stopped it mid-catalog): its place is parked, so the resume
                                # slot or crawl-retry continues from that page instead of page 1
                                save_parked(lake, run_date, rid, res.resume_at)
                                page_stats["parked_partial"] += 1
                            else:  # read whole (or not a paged catalog): nothing left to resume
                                parked_path(lake, run_date, rid).unlink(missing_ok=True)  # crawl-retry got it
                        last = not (res.error and res.deferrable) or round_ == rounds - 1
                        # A pause (a block, or a 5xx's long Retry-After): not asked again before its Retry-After
                        # (at most MAX_STORE_WAIT), else a backoff. Never scheduled past the deadline: that store keeps
                        # this error row, and the next pass (a resume, crawl-retry, the retry pass) asks again.
                        paused = res.blocked or res.wait is not None
                        backoff = DEFERRED_BACKOFFS[min(round_, len(DEFERRED_BACKOFFS) - 1)]
                        due = time.monotonic() + (
                            store_wait(max(res.wait or 0.0, backoff)) if paused else 0.0
                        )
                        if not last and paused and deadline is not None and due >= deadline:
                            last = True
                            deferred["past_deadline"] = deferred.get("past_deadline", 0) + 1
                            res.error = f"not retried: its wait ends past the run's deadline; {res.error}"[
                                :300
                            ]
                        if last and rid in refusing and round_:
                            res.error = (
                                f"refused: answered a block to every catalog request in this run "
                                f"({refusing[rid]} attempts); last {res.error}"
                            )[:300]
                        if not last:
                            parked.append(res.roaster)
                            if paused:
                                not_before[rid] = due
                    done.append(res)
                    if len(done) == CHUNK:
                        flush(done)
                        done = []
            for r in held:  # suspects the lane never reached before the deadline
                stop_at_deadline(r)
            held.clear()
            if done:
                flush(done)
            queue = parked
            if queue and deadline is not None and time.monotonic() >= deadline:
                # deferred with a wait that ended before the deadline, but the round ran past it: not retried, each
                # keeping its error row for the next pass, and counted as the deadline's stop (connectors.end_status)
                deferred["past_deadline"] = deferred.get("past_deadline", 0) + len(queue)
                break
            if not queue:
                break
        if retried_ok:
            deferred["still_failing"] = sum(not ok for ok in retried_ok.values())
            deferred["refused"] = sum(1 for rid, ok in retried_ok.items() if not ok and rid in refusing)
        deferred |= {f"page_{k}": v for k, v in page_stats.items()}
    stuck: list[str] = []
    if stats["partial"]:
        try:
            stuck = partial_every_week(lake, run_date, {r.roaster_id for r in roasters})
        except Exception as e:  # noqa: BLE001 - a warning's read never fails the run
            log.warning("could not check for stores partial every week: %s", e)
        if stuck:
            log.warning(
                "%d stores ended partial in each of their last %d runs (never read whole): %s",
                len(stuck),
                PARTIAL_WEEKS,
                ", ".join(stuck),
            )
    return {
        "run_date": run_date,
        "roasters": len(roasters),
        "products": stats["products"],
        "by_adapter": {k: dict(v) for k, v in sorted(by_adapter.items())},
        "failures": failures[:50],
        "quarantined": sorted(quarantine),  # not fetched: a `crashed` row each (crashguard)
        "shopify_limiter": dict(shopify.stats),  # requests, 429s, platform-wide pauses, stores paused/parked
        "limiters": {
            name: dict(limiter.stats) for name, limiter in limiters.items()
        },  # the same, per platform
        "deferred": deferred,  # roasters per deferred round, and those still failing after them
        "skipped_deadline": skipped,  # not started: the deadline passed first
        "partial": stats["partial"],  # ok fetches that read only part of the catalog (fetches.partial)
        "partial_every_week": stuck,  # of them, the stores partial in each of their last PARTIAL_WEEKS runs
        # fetches the deadline stopped mid-catalog (read in part, or before a product: an error); with
        # skipped_deadline, what ends a crawl `deadline` (connectors.end_status)
        "stopped_deadline": stats["stopped_deadline"],
        # stores the deadline parked mid-catalog while blocked: one waiting out a page backoff when the window closed,
        # or one whose next backoff would end past it (crawl-retry resumes both)
        "parked_at_deadline": deferred.get("page_parked_at_deadline", 0),
        # stores not retried because their wait (a block's Retry-After or a backoff) ends past the deadline
        "not_retried_at_deadline": deferred.get("past_deadline", 0),
        "requests": stats["requests"],
        "http_429": stats["http_429"],
        "http_430": stats["http_430"],
        # stores whose first catalog attempt this run was refused (429/430/limiter) before serving a page
        "first_contact": {
            "stores": stats["first_contacts"],
            "refused": stats["first_refused"],
            "by_ip": {ip: dict(c) for ip, c in sorted(by_ip.items())},
        },  # fmt: skip
    }
