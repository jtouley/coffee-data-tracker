"""WooCommerce stores expose the public Store API at /wp-json/wc/store/v1/products."""

from __future__ import annotations

import html as htmllib
import json
import logging
import re
from collections.abc import Iterator
from urllib.parse import quote, unquote, urlsplit

import httpx

from ..http import (
    Blocked,
    DeadlineReached,
    FetchError,
    PartialCatalog,
    PoliteClient,
    RobotsUnavailable,
    SiteDisallowed,
    Unavailable,
    block_status,
    causes,
    challenged,
    server_pause,
)
from ..models import CatalogItem, Roaster, Variant, currency_code, parse_grams, payload_hash
from ..sitemap import REFUSAL_STATUSES, sitemap_urls
from ..text import html_to_text
from . import generic

# No cap on pages or on variation prices: the whole catalog is read, or the fetch fails, or it is stored as partial
# (the run's deadline, or a count that differs from the store's X-WP-Total). The owner removed every cap on
# 2026-11-02: MAX_VARIATION_LOOKUPS = 150 left 48 of 201 stores' sizes unpriced, and MAX_PAGES = 20 cut
# villageofartisans.com at 2,000 products.
#
# The most a page holds, the Store API's documented maximum: `per_page` "Defaults to `10`. Maximum `100`."
# (docs/apis/store-api/README.md, "Pagination"; src/StoreApi/Routes/V1/Products.php, `per_page` maximum 100).
PER_PAGE = 100
# A page that times out is asked for again in smaller pages, these sizes in turn, and the rest of the catalog at the
# smallest that answered: volunteercoffee.com's 54 products embed 3,419 variations, 690 KB that took 41 s at 100 a
# page (the client gives up at 15 s), so it failed every week. Each size divides PER_PAGE and the one before it, so
# the products already read stay at the same offsets.
TIMEOUT_PER_PAGE = (25, 5)
# A listing that shows nothing new for this many positions in a row is asked for no more of those the store counts: a
# wrong count must not hold a worker for the whole window. No cap on a catalog: any new product starts the run again,
# and what was read is stored as partial.
MAX_BARREN = 10 * PER_PAGE
MAX_BARREN_PAGES = 100  # the same limit in requests, for a store read a few positions at a time
DEFAULT_PER_PAGE = 10  # what the Store API answers a request with no per_page
MAX_SLUG_FAILURES = 3  # product addresses in a row that fail, and
MAX_SLUG_MISSES = 50  # that are no product, before a catalog read by slug (_read_by_slug) stops
# A bulk variations query the store rejects outright (an old Store API's 400 on type=variation, or a WAF's 403 that
# is no challenge): every size is asked for on its own instead, spaced as any request.
BULK_REJECTED_STATUSES = (400, 403)

log = logging.getLogger(__name__)


def _price(prices: dict | None) -> float | None:
    prices = prices or {}
    raw = prices.get("price")
    if raw in (None, ""):
        return None
    return int(raw) / 10 ** int(prices.get("currency_minor_unit", 2))


def _currency(prices: dict | None) -> str | None:
    """The price's currency as the Store API states it: `prices.currency_code`, "Currency code (in ISO format) for
    returned prices" (src/StoreApi/Schemas/V1/AbstractSchema.php, get_store_currency_properties; added to every
    `prices` by ProductSchema::prepare_product_price_response through prepare_currency_response; "currency_code":
    "GBP" in docs/apis/store-api/resources-endpoints/products.md). aromacoffee.co.za states ZAR."""
    return currency_code((prices or {}).get("currency_code"))


def _term_names(parent_attrs: list) -> dict[str, dict[str, str]]:
    """The parent's attributes (ProductSchema::get_attributes): attribute name (lowercased) -> term slug -> term name.
    A taxonomy attribute's terms are {id, name, slug}; a custom one's have slug = name."""
    out: dict[str, dict[str, str]] = {}
    for a in parent_attrs or []:
        if not isinstance(a, dict):
            continue
        terms = out.setdefault(str(a.get("name") or "").lower(), {})
        for t in a.get("terms") or []:
            if isinstance(t, dict) and t.get("slug") not in (None, "") and t.get("name") not in (None, ""):
                terms[str(t["slug"])] = str(t["name"])
    return out


def _size_label(attrs: list[dict], parent_attrs: list | None = None) -> str:
    """A variation's readable size, from its attributes. The Store API lists each variation's attributes as
    {name, value}, where a taxonomy attribute's value is the term's slug ("12-oz"; ProductSchema::get_variations):
    the readable name ("12 oz") is the term's, in the parent's own `attributes[].terms` in the same response, matched
    by attribute name, then by slug. A value that matches no term (a custom attribute, whose slug is its name) is kept
    as it is; a null value ("any") is empty."""
    names = _term_names(parent_attrs or [])
    words = []
    for a in attrs:
        value = a.get("value")
        if value in (None, ""):
            words.append("")
            continue
        value = str(value)
        words.append(names.get(str(a.get("name") or "").lower(), {}).get(value, value))
    return " ".join(words)


def parse_product(
    p: dict,
    roaster: Roaster,
    variation_prices: dict[str, float | None] | None = None,
    variation_stock: dict[str, bool | None] | None = None,
    gone: set[str] | None = None,
    variation_currency: dict[str, str | None] | None = None,
) -> CatalogItem:
    """variation_prices: variation id -> price, fetched separately because the listing only carries a range.
    variation_stock: variation id -> its own is_in_stock, from the same lookup; a size without one takes the
    parent's (in stock when any size is). gone: variation ids whose own lookup answered 404 (the size no longer
    exists): left out of the product, never stored with a null price. variation_currency: variation id -> the
    currency its own price states, from the same lookup; a size priced from the listing, or whose lookup states
    none, takes the listing's."""
    tags = sorted(
        {t["name"] for t in p.get("tags", []) if isinstance(t, dict)}
        | {c["name"] for c in p.get("categories", []) if isinstance(c, dict)}
    )
    variations = [v for v in p.get("variations") or [] if isinstance(v, dict)]
    stock = p.get("is_in_stock")
    currency = _currency(p.get("prices"))
    if variations:
        variants = []
        for v in variations:
            if gone and str(v["id"]) in gone:
                continue
            label = _size_label(v.get("attributes") or [], p.get("attributes"))
            vid = str(v["id"])
            price = (variation_prices or {}).get(vid)
            own = (variation_stock or {}).get(vid)
            variants.append(
                Variant(
                    variant_id=vid,
                    title=label,
                    price_usd=price,
                    grams=parse_grams(label),
                    available=stock if own is None else own,
                    currency=(variation_currency or {}).get(vid) or currency,
                )
            )
    else:
        name = html_to_text(p.get("name"))
        variants = [
            Variant(
                variant_id=str(p["id"]),
                title=name,
                price_usd=_price(p.get("prices")),
                grams=parse_grams(name),
                available=stock,
                currency=currency,
            )
        ]
    images = [i for i in p.get("images") or [] if isinstance(i, dict)]
    body = "\n".join(
        filter(None, [html_to_text(p.get("short_description")), html_to_text(p.get("description"))])
    )
    return CatalogItem(
        roaster_id=roaster.roaster_id,
        product_id=str(p["id"]),
        handle=p.get("slug") or str(p["id"]),
        url=p.get("permalink") or f"https://{roaster.host}/?p={p['id']}",
        title=html_to_text(p.get("name")),
        platform="woocommerce",
        product_type=p.get("type") or "",
        tags=tags,
        image=images[0].get("src") if images else None,
        variants=variants,
        body_text=body,
        # The listing payload only: variation_prices depend on how the fetch went (a failed lookup), so hashing them
        # would change the hash of an unchanged product on a repeated fetch.
        payload_hash=payload_hash(p),
    )


def _needs_variation_prices(p: dict) -> bool:
    rng = (p.get("prices") or {}).get("price_range") or {}
    return bool(p.get("variations")) and rng.get("min_amount") != rng.get("max_amount")


def _variation_ids(p: dict) -> list[str]:
    return [str(v["id"]) for v in p.get("variations") or [] if isinstance(v, dict) and "id" in v]


def _timed_out(e: BaseException) -> bool:
    return any(isinstance(c, httpx.TimeoutException) for c in causes(e))


class _Listing:
    """What a Store API products query said about itself: X-WP-Total, the store's own count of the query's items; and
    `query_dropped`, the store redirected the request to a URL without our query, so it answers its default page (10
    products) whatever page is asked for."""

    def __init__(self) -> None:
        self.total: int | None = None
        self.query_dropped = False


def _header_int(r: httpx.Response, name: str) -> int | None:
    value = r.headers.get(name, "").strip()
    return int(value) if value.isdigit() else None


def _store_count(r: httpx.Response, read: int) -> int | None:
    """On a query's first page of `read` items, shorter than the `per_page` asked: how many items the store's own
    headers say the query has, when every count header present says there are more than were read, and at least one
    is present. X-WP-Total counts the items; X-WP-TotalPages the pages, at the page size the store used (`read`).
    None: no header, or one that the first page already reaches (a store that honours `per_page` with a count above
    its catalog is never asked for more when its X-WP-TotalPages says 1)."""
    total, pages = _header_int(r, "x-wp-total"), _header_int(r, "x-wp-totalpages")
    if total is None and pages is None:
        return None
    if (total is not None and total <= read) or (pages is not None and pages <= 1):
        return None
    return total if total is not None else (pages or 0) * read


def _product_page(data: object, host: str) -> set[str]:
    """The product ids of a listing page; FetchError when it isn't a list."""
    if not isinstance(data, list):
        raise FetchError(f"unexpected Store API payload from {host}")
    return {str(p.get("id")) for p in data if isinstance(p, dict)}


def _smaller(per_page: int, offset: int) -> int:
    """The page size to ask for after a page at `per_page` timed out at `offset`: the first TIMEOUT_PER_PAGE size
    below `per_page`, brought down to the largest size at most that which divides `offset`, so the products already
    read stay whole pages (a store capped at 48, timing out at offset 48, is asked for 24). 0: none is left."""
    for target in TIMEOUT_PER_PAGE:
        if target < per_page:
            return max(s for s in range(1, target + 1) if offset % s == 0)
    return 0


class PagingStopped(FetchError):
    """A page after a short one that the store counted past (_Walk.past_short) failed, and not as a refusal: the query
    ends here, and `fetch` stores what was read as partial (never an error with nothing stored). refused: the store
    answered 401 or 403 (_rest_by_slug), so it is asked for nothing more, prices included."""

    refused = False


def _pause(e: FetchError) -> bool:
    """A pause (429, 430, 503, or a 5xx with a long Retry-After), a challenge, a closed store, a robots.txt that
    didn't answer, or the deadline: ingest.run defers or counts the store on these, so what was read before one is
    never stored as a partial catalog here."""
    if challenged(e) or block_status(e):
        return True
    return any(
        isinstance(c, (DeadlineReached, RobotsUnavailable, Unavailable))
        or (isinstance(c, httpx.HTTPStatusError) and server_pause(c.response) is not None)
        for c in causes(e)
    )


def _refusal(e: FetchError) -> bool:
    """A failure that is the store's or the run's answer, not one page's trouble: a _pause, a 401 or 403, or an
    address robots.txt disallows."""
    return _pause(e) or e.status in (401, 403) or any(isinstance(c, Blocked) for c in causes(e))


class _Walk:
    """Where a Store API products query is: the position (`offset`) and size (`per_page`) of the page to ask for next.

    Every position the store counts (`count`: _store_count, 0 when unknown) is asked for, since a short page has two
    causes that look the same. The store caps `per_page` (WooCommerce's default page is 10): the page ends where the
    next begins. Or it counts products it doesn't list (WooCommerce counts and cuts the page, and a plugin leaves
    products out after): the page covers `per_page` positions, however few it shows. So after a short first page of n,
    the next is asked for at n a page from position n, which skips nothing either way. It shows new products on a
    capped store. Nothing new there (`probing`) means there is no cap, unless X-WP-TotalPages was worked out from a
    smaller page than was asked for (`honoured`), and the walk goes on after the first page's own positions, at its
    size."""

    def __init__(self) -> None:
        self.offset, self.per_page = 0, PER_PAGE
        self.count = 0
        self.first_size = PER_PAGE  # the per_page the first page was asked at
        self.probing = False
        self.honoured = True  # the store's page count, if any, fits the per_page asked for
        self.past_short = False  # read on past a page shorter than per_page
        self.barren = self.barren_pages = 0  # positions, and pages, in a row that showed nothing new
        self.seen: set[str] = set()
        self.last: set[str] = set()  # the products of the last page that listed any

    def failed(self, e: FetchError) -> None:
        """After a page failed: ask for a smaller one after a timeout (_smaller), else raise."""
        size = _smaller(self.per_page, self.offset) if _timed_out(e) else 0
        if size:
            self.per_page = size
            return
        if self.past_short and not _refusal(e):
            why = "timed out" if _timed_out(e) else "failed"
            page = self.offset // self.per_page + 1
            raise PagingStopped(f"{why} at page {page} ({self.per_page} a page, {self.offset} read)") from e
        raise e

    def read(self, ids: set[str], n: int, r: httpx.Response) -> bool:
        """After a page of `n` products: move to the next one. False: that was the last."""
        new, repeat = not ids <= self.seen, bool(ids) and ids == self.last
        self.seen |= ids
        self.last = ids or self.last
        if self.offset == 0:
            self.first_size, self.count = self.per_page, _store_count(r, n) or 0
            self.honoured = _header_int(r, "x-wp-totalpages") in (None, -(-self.count // self.per_page))
            if 0 < n < self.per_page and self.count:
                self.offset = self.per_page = n
                self.probing = self.past_short = True
                return True
        elif self.probing and not new and self.honoured:  # no cap
            self.offset = self.per_page = self.first_size
            self.probing = False
            return self.offset < self.count
        self.probing = False
        full = n >= self.per_page
        self.offset += max(n, self.per_page)
        if full and not self.past_short:
            return new
        self.past_short = True
        end = self.count + self.per_page if full else self.count
        return self.offset < end and not repeat and not self._barren(new)

    def _barren(self, new: bool) -> bool:
        """Whether the pages up to this one have shown nothing new for too long (MAX_BARREN)."""
        self.barren = 0 if new else self.barren + self.per_page
        self.barren_pages = 0 if new else self.barren_pages + 1
        return self.barren >= MAX_BARREN or self.barren_pages >= MAX_BARREN_PAGES


def _pages(
    client: PoliteClient, url: str, host: str, listing: _Listing | None = None, **params: str | int
) -> Iterator[list[dict]]:
    """Every page of a Store API products query: until a short page, or, when the store's own count headers say there
    is more (`_store_count`: every one present agrees), until every position it counts was asked for (`_Walk`). A store
    that ignores `page` and repeats a page ends it too, and so do MAX_BARREN positions that show nothing new. A store
    that ignores `page` and answers a different sample each time is read for its own count plus one page. A page that
    times out is asked for again at the next smaller size (TIMEOUT_PER_PAGE, see `_smaller`), from the same offset.
    listing.total: the first page's X-WP-Total (never `Link`, which real stores send HTML-escaped:
    `page=2#038;per_page=1`); `fetch` marks a count that differs from what was read as partial. A listing whose store
    redirects the query away ends at its first page (listing.query_dropped; _read_by_slug reads the rest)."""
    walk = _Walk()
    more = True
    while more:
        page = walk.offset // walk.per_page + 1
        try:
            data, r = client.fetch_json_response(url, per_page=walk.per_page, page=page, **params)
            ids = _product_page(data, host)
        except FetchError as e:
            walk.failed(e)
            continue
        if listing is not None and listing.total is None:
            listing.total = _header_int(r, "x-wp-total")
        more = walk.read(ids, len(data), r)
        if listing is not None and r.history and not r.url.query:
            listing.query_dropped, more = True, False
        yield data


def _batches(products: list[dict]) -> Iterator[list[dict]]:
    """Parents grouped so that their listed variations fill about one page each."""
    batch: list[dict] = []
    size = 0
    for p in products:
        n = len(_variation_ids(p))
        if batch and size + n > PER_PAGE:
            yield batch
            batch, size = [], 0
        batch.append(p)
        size += n
    if batch:
        yield batch


def _lookup(client: PoliteClient, base: str, vid: str) -> dict | None:
    """One variation, asked for on its own; None when the store answers 404: the size no longer exists (the store
    has no value for it), so it is dropped from the product. Any other failure fails the fetch (never a null price
    for a size the store prices): a challenge or a block (429, 430, 503 once the client's retries are spent) as such,
    so ingest.run counts it as a refusal or defers the store; anything else as the fetch's error, asked again next
    pass."""
    if not (vid.isascii() and vid.isdigit()):
        # A variation id is a WordPress post id: only digits ever go into the path (security review F7). Anything
        # else is no size the Store API could answer for: dropped like a 404, the rest of the store read as usual.
        log.warning("variation id isn't a number, size dropped: %r", vid[:40])
        return None
    try:
        v = client.fetch_json(f"{base}/{vid}")
    except DeadlineReached:
        raise
    except FetchError as e:
        if challenged(e) or block_status(e):  # a refusal or a pause, not an unknown price (ingest.run)
            raise
        if e.status == 404 and not isinstance(e, Blocked):
            return None
        raise FetchError(f"variation {vid}: {e}", status=e.status) from e
    if not isinstance(v, dict):
        raise FetchError(f"variation {vid}: unexpected Store API payload")
    return v


def _bulk_goes_on(e: FetchError) -> bool:
    """After a bulk variations query failed, whether the next batch is asked for in bulk: yes when only a later page
    failed (PagingStopped), no when the store rejects the query outright (BULK_REJECTED_STATUSES, with no challenge).
    Any other failure is raised."""
    if isinstance(e, PagingStopped):
        return True
    if isinstance(e, (DeadlineReached, Blocked)) or e.status not in BULK_REJECTED_STATUSES or challenged(e):
        raise e
    return False


def variation_prices(
    client: PoliteClient,
    base: str,
    host: str,
    products: list[dict],
    prices: dict[str, float | None],
    stock: dict[str, bool | None] | None = None,
    gone: set[str] | None = None,
    currencies: dict[str, str | None] | None = None,
) -> None:
    """Fills `prices` (variation id -> price), `stock` (variation id -> its own is_in_stock) and `currencies`
    (variation id -> the currency its price states) for every variation
    of `products`, in bulk: the Store API's products endpoint lists variations with their prices when asked for
    type=variation, filtered to their parents with `parent` (docs/apis/store-api/resources-endpoints/products.md,
    "Product Variations" and the `parent` and `type` parameters; ProductQuery::prepare_objects_query maps
    type=variation to post_type product_variation and `parent` to post_parent__in). About one request per 100
    variations, instead of one per variation.

    Each variation the bulk query returns is matched to the batch by its own `parent` id: one whose parent isn't in
    the batch means the store ignored the filter, so the rest of that batch is asked for one by one, and the next
    batch tries in bulk again. A published variation the parent doesn't list (an unpriced leftover the listing's
    get_visible_children leaves out) is simply not wanted: it never turns bulk off. A size the bulk query didn't
    return is asked for on its own. A store that rejects the bulk query outright (BULK_REJECTED_STATUSES, with no
    challenge) has every remaining size asked for on its own, spaced as usual. A size whose own lookup answers 404 no
    longer exists: it goes into `gone`, and is left out of its product. Any other failed request fails the fetch
    (_lookup): never a null price, or a null stock, for a size the store has."""
    stock = {} if stock is None else stock
    gone = set() if gone is None else gone
    currencies = {} if currencies is None else currencies
    wanted = {vid for p in products for vid in _variation_ids(p)}
    bulk = True
    for batch in _batches(products):
        if not bulk:
            break
        mine = {vid for p in batch for vid in _variation_ids(p)}
        ids = [str(p["id"]) for p in batch]
        parents = set(ids)
        try:
            for data in _pages(client, base, host, type="variation", parent=",".join(ids)):
                foreign = False
                for v in data:
                    if not isinstance(v, dict) or "id" not in v:
                        continue
                    if str(v.get("parent")) not in parents:
                        foreign = (
                            True  # the store ignored `parent` (or `type`): not a variation of this batch
                        )
                        continue
                    vid = str(v["id"])
                    if vid in wanted:
                        prices[vid] = _price(v.get("prices"))
                        stock[vid] = v.get("is_in_stock")
                        currencies[vid] = _currency(v.get("prices"))
                # every listed size priced, or an empty page: nothing more to ask in bulk (what's left is looked up)
                if foreign or not data or mine <= prices.keys():
                    break
        except FetchError as e:
            bulk = _bulk_goes_on(e)
            log.info(
                "%s: bulk variations query ended (%s): the sizes left are asked for on their own", host, e
            )
    for vid in sorted(wanted - prices.keys(), key=lambda x: (len(x), x)):
        one = _lookup(client, base, vid)
        if one is None:
            gone.add(vid)
            continue
        prices[vid] = _price(one.get("prices"))
        stock[vid] = one.get("is_in_stock")
        currencies[vid] = _currency(one.get("prices"))


# The Store API's path. A store whose robots.txt disallows it to us (Yoast's `Disallow: /wp-json/` and
# `Disallow: /?rest_route=` under `User-agent: *`: martinhenrycoffee.com, 2026-11-16) is read the way robots.txt does
# allow: its sitemap, then each product page's JSON-LD (adapters.generic), under the same rules and spacing.
STORE_API_PATH = "/wp-json/wc/store/v1/products"


# A WooCommerce product page, as WordPress and WooCommerce's own templates print it. The product's post id is the
# Store API's product id: WordPress's body class `postid-<id>` (get_body_class), WooCommerce's `<div id="product-<id>">`
# (content-single-product.php), or the `<link rel="shortlink" href="...?p=<id>">` WordPress prints (wp_shortlink_wp_head).
_POSTID = re.compile(r"<body\b[^>]*\bclass=[\"'][^\"']*\bpostid-(\d+)\b", re.I)
_BODY = re.compile(r"<body\b[^>]*\bclass=[\"']([^\"']*)[\"']", re.I)
_PRODUCT_DIV = re.compile(r"<div\b[^>]*\bid=[\"']product-(\d+)[\"'][^>]*>", re.I)
_SHORTLINK = re.compile(
    r"<link\b(?=[^>]*\brel=[\"']shortlink[\"'])[^>]*\bhref=[\"'][^\"']*[?&](?:amp;)?p=(\d+)", re.I
)
# A variable product's sizes, inline in its add-to-cart form (single-product/add-to-cart/variable.php): each
# variation's id, attribute values, display_price and is_in_stock. `false` when the product has more variations than
# the store's woocommerce_ajax_variation_threshold (30 by default): the form then asks for each one by AJAX.
_VARIATIONS = re.compile(r"\bdata-product_variations=([\"'])(.*?)\1", re.S)
# Each attribute's <select name="attribute_pa_size"> in the same form (wc_dropdown_variation_attribute_options): a
# taxonomy attribute's option value is the term's slug ("12-oz"), its text the term's name ("12 oz"), which is what the
# Store API route's sizes are titled with (_size_label). A custom attribute's value is its text.
_SELECT = re.compile(r"<select\b[^>]*\bname=[\"'](attribute_[^\"']+)[\"'][^>]*>(.*?)</select>", re.S | re.I)
_OPTION = re.compile(r"<option\b[^>]*\bvalue=[\"']([^\"']*)[\"'][^>]*>(.*?)</option>", re.S | re.I)
_CLASS = re.compile(r"\bclass=[\"']([^\"']*)[\"']", re.I)
# Its categories and tags (single-product/meta.php): the names the Store API lists as `categories` and `tags`.
_META = re.compile(r"<span\b[^>]*\bclass=[\"'](?:posted_in|tagged_as)[\"'][^>]*>(.*?)</span>", re.S | re.I)
_TAG_LINK = re.compile(r"<a\b[^>]*\brel=[\"']tag[\"'][^>]*>(.*?)</a>", re.S | re.I)


def post_id(page: str) -> str | None:
    """The product's post id on its own page (the Store API's product id), or None."""
    # The body class and the shortlink name the queried post itself; the product div comes before any related
    # product's in the template, and those are list items without an id (content-product.php).
    for rx in (_POSTID, _SHORTLINK, _PRODUCT_DIV):
        if m := rx.search(page):
            return m.group(1)
    return None


def is_other_page(page: str) -> bool:
    """The page says it is a WordPress archive (a product category among them), an ordinary page or a blog post
    (get_body_class: `archive`, `page-id-<id>`, `single-post`), so having no product is what it should have."""
    classes = m.group(1).split() if (m := _BODY.search(page)) else []
    return any(c in ("archive", "blog", "single-post") or c.startswith("page-id-") for c in classes)


def page_variations(page: str) -> list[dict] | None:
    """The variations inline in the page's add-to-cart form, or None when it has none (a simple product, or more
    variations than the store shows inline)."""
    if not (m := _VARIATIONS.search(page)):
        return None
    try:
        data = json.loads(htmllib.unescape(m.group(2)))
    except ValueError:
        return None
    return (
        [v for v in data if isinstance(v, dict) and "variation_id" in v] if isinstance(data, list) else None
    )


def _option_names(page: str) -> dict[str, dict[str, str]]:
    """The variation form's attributes: `attribute_<name>` (lowercased) -> option value -> its text."""
    out: dict[str, dict[str, str]] = {}
    for name, body in _SELECT.findall(page):
        opts = out.setdefault(name.lower(), {})
        for value, text in _OPTION.findall(body):
            value, text = htmllib.unescape(value), html_to_text(text)
            if value and text:
                opts[value] = text
    return out


def _product_classes(page: str, pid: str) -> list[str]:
    for m in _PRODUCT_DIV.finditer(page):
        if m.group(1) == pid and (c := _CLASS.search(m.group(0))):
            return c.group(1).split()
    return []


def _page_sizes(page: str, variations: list[dict], currency: str | None) -> list[Variant]:
    """A variable product's sizes, from the variations its page has inline."""
    names = _option_names(page)
    sizes = []
    for v in variations:
        attrs = a if isinstance(a := v.get("attributes"), dict) else {}
        label = " ".join(
            names.get(str(k).lower(), {}).get(str(a), str(a)) if a else "" for k, a in attrs.items()
        )
        stock = v.get("is_in_stock")
        sizes.append(
            Variant(
                variant_id=str(v["variation_id"]),
                title=label,
                price_usd=_to_price(v.get("display_price")),
                grams=parse_grams(label),
                available=stock if isinstance(stock, bool) else None,
                currency=currency,
            )
        )
    return sizes


def parse_page(page: str, url: str, roaster: Roaster) -> CatalogItem | None:
    """A WooCommerce product page read in place of the Store API (a store whose robots.txt disallows it), with the
    Store API's identity, so the product keeps its coffee_id and its sizes their price series:
    - product_id: its post id (post_id), platform `woocommerce`;
    - a variable product's sizes: each variation's id, its attribute values joined by a space, a taxonomy term's
      slug read as its name from the form's options as _size_label reads it from the Store API (`Ground Drip 12 oz`;
      an `any` attribute is empty), display_price, is_in_stock;
    - a simple product (its `product-type-simple` class): one size whose id is the product's, titled with its name,
      as parse_product does; a page that doesn't say its type keeps the JSON-LD's offers;
    - product_type (`simple`, `variable`...) from its `product-type-` class; tags from its category and tag links.
    A page without a post id keeps the JSON-LD's ids and platform `generic` (generic.page_item); a variable product
    whose sizes aren't inline keeps the JSON-LD's offers, under its post id."""
    base = generic.page_item(page, url, roaster)
    if base is None or (pid := post_id(page)) is None:
        return base
    classes = _product_classes(page, pid)
    kind = next((c.removeprefix("product-type-") for c in classes if c.startswith("product-type-")), "")
    currency = next((v.currency for v in base.variants if v.currency), None)
    variations = page_variations(page)
    variants = base.variants
    if variations:
        variants = _page_sizes(page, variations, currency)
    elif kind == "simple" and len(base.variants) == 1:
        one = base.variants[0]
        variants = [
            one.model_copy(update={"variant_id": pid, "title": base.title, "grams": parse_grams(base.title)})
        ]
    tags = sorted({html_to_text(t) for span in _META.findall(page) for t in _TAG_LINK.findall(span)} - {""})
    return base.model_copy(
        update={
            "product_id": pid,
            "platform": "woocommerce",
            "product_type": kind,
            "tags": tags,
            "variants": variants,
            "payload_hash": payload_hash({"jsonld": base.payload_hash, "variations": variations}),
        }
    )


def _to_price(value: object) -> float | None:
    try:
        return float(value) if value not in (None, "") else None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _slug_product(client: PoliteClient, base: str, slug: str) -> dict | None:
    """The product at its own Store API address, `products/<slug>` (WooCommerce's ProductsBySlug route), as the
    listing would give it. None: a 404 (no product of the catalog, or one that's gone), a variation, or another
    product's slug (a slug that is a number reads as a product id)."""
    try:
        p = client.fetch_json(f"{base}/{quote(slug, safe='')}")
    except FetchError as e:
        if e.status == 404 and not _refusal(e):
            return None
        raise
    if not isinstance(p, dict) or not p.get("id") or p.get("parent"):
        return None
    return p if unquote(str(p.get("slug"))) == slug else None


def _product_slugs(urls: list[str], raw: list[dict]) -> list[str]:
    """The last part of each product page's address among a sitemap's `urls`, each once. Product pages are those under
    the first part of the listed products' own addresses (`/product/` in `/product/<slug>/` and
    `/product/<category>/<slug>/`), or, when those share none, the addresses that look like one."""
    paths = [urlsplit(str(p.get("permalink") or "")).path.strip("/").split("/") for p in raw]
    bases = {p[0] if len(p) > 1 else "" for p in paths}
    base = bases.pop() if len(bases) == 1 else ""
    pages = (
        [u for u in urls if urlsplit(u).path.startswith(f"/{base}/")] if base else generic.product_urls(urls)
    )
    slugs = dict.fromkeys(unquote(urlsplit(u).path.rstrip("/").rsplit("/", 1)[-1]) for u in pages)
    return [
        s for s in slugs if s.strip(".") and not {"/", "\\"} & set(s)
    ]  # one part of a path, never several


def _as_listed(raw: list[dict], found: list[dict], count: int | None) -> tuple[list[dict], bool]:
    """Of the products `found` by slug, those that belong to the listing that counts `count` more than the `raw` it
    showed, and whether a sold-out one leaves that in doubt. A store can hide sold-out products: its listing shows
    and counts none, and each still answers by slug. So when the listing showed none, they are left out if the count
    is met without them; if it isn't, one may stand in for a product not read."""
    in_stock = [p for p in found if p.get("is_in_stock") is not False]
    if len(in_stock) == len(found) or any(p.get("is_in_stock") is False for p in raw):
        return found, False
    return (in_stock, False) if len(in_stock) == count else (found, True)


def _ask_slugs(client: PoliteClient, base: str, slugs: list[str], found: list[dict]) -> list[str]:
    """Reads each slug's product into `found`; the ones that couldn't be read, with why. Stops at MAX_SLUG_FAILURES
    failures in a row and at MAX_SLUG_MISSES addresses in a row that are no product, and says so; a refusal is
    raised."""
    failed: list[str] = []
    failures = misses = 0
    for slug in slugs:
        if failures == MAX_SLUG_FAILURES or misses == MAX_SLUG_MISSES:
            failed.append(f"stopped at {slug}, after {failures or misses} addresses in a row with no product")
            break
        try:
            p = _slug_product(client, base, slug)
        except FetchError as e:
            if _pause(e) or e.status in (401, 403):
                raise
            failed.append(f"{slug} ({e})")
            failures += 1
            continue
        failures, misses = 0, 0 if p else misses + 1
        if p:
            found.append(p)
    return failed


def _read_by_slug(client: PoliteClient, base: str, host: str, raw: list[dict], total: int | None) -> None:
    """The rest of a catalog whose store redirects every query away, so its listing can't be paged: each product page
    the sitemap lists is asked for by its slug, which needs no query. Same client: robots.txt, pacing and the
    deadline apply. A listed product is asked for first (one whose slug isn't a number, which would read as an id): no
    answer, and the store has no such route.

    Every slug is asked for (_ask_slugs) even once the count is reached: a product hidden from the listing answers
    here too, and must not stand in for one not read yet. PagingStopped (the catalog is partial) when a sitemap
    or a product couldn't be read, or the store gives no count to check the catalog against."""
    listed_slugs = [unquote(str(p.get("slug"))) for p in raw]
    probe = next((s for s in listed_slugs if not s.isdigit()), None)
    if probe is None or _slug_product(client, base, probe) is None:
        raise PagingStopped("the store drops page numbers, and gives no product by its slug")
    failed: list[str] = []  # sub-sitemaps, then products
    slugs = [s for s in _product_slugs(sitemap_urls(client, host, failed), raw) if s not in listed_slugs]
    if len(slugs) > generic.MAX_PRODUCT_PAGES:
        failed.append(f"{len(slugs) - generic.MAX_PRODUCT_PAGES} products past the cap")
    found: list[dict] = []
    try:
        failed += _ask_slugs(client, base, slugs[: generic.MAX_PRODUCT_PAGES], found)
    finally:  # a refusal or the deadline too
        listed, doubt = _as_listed(raw, found, total and total - len(raw))
        raw += listed
    if total is None:
        raise PagingStopped("read by slug, with no X-WP-Total to check it against")
    if failed or doubt:
        why = failed[0] if failed else "sold-out products the listing may not count"
        raise PagingStopped(f"read by slug, {len(failed)} unread: {why}")


def _rest_by_slug(
    client: PoliteClient, base: str, host: str, raw: list[dict], total: int | None
) -> PagingStopped | None:
    """_read_by_slug, when the listing's one page wasn't the whole catalog. What left the rest incomplete, if
    anything did: a refusal of its addresses ends the read there, and what was read is stored as partial. A _pause is
    raised."""
    whole = len(raw) < DEFAULT_PER_PAGE if total is None else len(raw) >= total
    if whole:
        return None
    try:
        _read_by_slug(client, base, host, raw, total)
    except PagingStopped as e:
        return e
    except FetchError as e:
        if _pause(e):
            raise
        stopped = PagingStopped(
            f"the store drops page numbers, and the rest couldn't be read ({type(e).__name__}: {e})"
        )
        stopped.refused = e.status in (401, 403)
        return stopped
    return None


def _read_listing(
    client: PoliteClient, base: str, host: str, listing: _Listing, raw: list[dict]
) -> PagingStopped | None:
    """Reads the catalog's listing into `raw`, each product once. The failure that ended it early, if one did: what
    was read is still priced and stored."""
    listed: set[str] = set()
    try:
        for data in _pages(client, base, host, listing):
            for p in (p for p in data if isinstance(p, dict)):
                if (pid := str(p.get("id"))) in listed:  # a page that overlaps an earlier one: read once
                    continue
                listed.add(pid)
                raw.append(p)
    except PagingStopped as e:
        return e
    return None


class _Sizes:
    """The prices, stock and currency of a catalog's sizes, by variation id. gone: sizes whose own lookup answered
    404: they no longer exist, and are left out."""

    def __init__(self) -> None:
        self.prices: dict[str, float | None] = {}
        self.stock: dict[str, bool | None] = {}
        self.gone: set[str] = set()
        self.currencies: dict[str, str | None] = {}

    def share(self, products: list[dict]) -> None:
        """The sizes that all have their product's own price: the listing's."""
        for p in products:
            if not _needs_variation_prices(p):
                self.prices |= dict.fromkeys(_variation_ids(p), _price(p.get("prices")))

    def read(self, client: PoliteClient, base: str, host: str, products: list[dict]) -> None:
        self.share(products)
        needs = [p for p in products if _needs_variation_prices(p)]
        variation_prices(client, base, host, needs, self.prices, self.stock, self.gone, self.currencies)

    def whole(self, p: dict) -> bool:
        """Every size of the product is priced or known gone."""
        return self.prices.keys() | self.gone >= set(_variation_ids(p))

    def parse(self, p: dict, roaster: Roaster) -> CatalogItem:
        return parse_product(p, roaster, self.prices, self.stock, self.gone, self.currencies)


def _kept(e: FetchError, stopped: PagingStopped | None, by_slug: bool) -> bool:
    """Whether what was read before `e` is stored, as partial: at the deadline and at a PagingStopped; when the
    listing had already ended early, unless the store refused; and past the listing (_rest_by_slug), unless it asked
    for a pause."""
    if isinstance(e, (DeadlineReached, PagingStopped)):
        return True
    return not _pause(e) if by_slug else stopped is not None and not _refusal(e)


class _StoreApiDisallowed(Exception):
    """robots.txt disallows the Store API's first listing page itself: nothing was read from the API."""


def fetch(client: PoliteClient, roaster: Roaster) -> list[CatalogItem]:
    try:
        return _store_api(client, roaster)
    except _StoreApiDisallowed:
        pass
    # Every page the generic path reads is checked against the same robots.txt (a product page it disallows is
    # Blocked like any other) and spaced the same; nothing here asks for the Store API again.
    client.note_route(
        f"generic: robots.txt disallows the Store API ({STORE_API_PATH}); sitemap and product pages"
    )
    items = generic.read_pages(
        client, roaster, declared=True, parse=parse_page, refusals=REFUSAL_STATUSES, other_page=is_other_page
    )
    if not items:
        # the sitemap lists no product page: not an empty catalog, still the robots block it was
        raise Blocked(f"https://{roaster.host}{STORE_API_PATH} (and no product page in its sitemap)")
    return items


def _first_read(
    client: PoliteClient, base: str, host: str, listing: _Listing, raw: list[dict]
) -> PagingStopped | None:
    """_read_listing. Only a block on the first listing page's own URL, before anything was read, turns into the
    sitemap path (_StoreApiDisallowed): a store closed to us (SiteDisallowed) stays closed. A robots.txt answered with
    a 401 or 403 (robots_status) disallows everything because it refused us: a refusal, never a reason to read the
    store another way."""
    try:
        return _read_listing(client, base, host, listing, raw)
    except Blocked as e:
        if raw or isinstance(e, SiteDisallowed) or e.robots_status is not None or str(e) != base:
            raise
        raise _StoreApiDisallowed(str(e)) from e


def _store_api(client: PoliteClient, roaster: Roaster) -> list[CatalogItem]:
    base = f"https://{roaster.host}{STORE_API_PATH}"
    raw: list[dict] = []
    sizes = _Sizes()
    listing = _Listing()
    stopped: PagingStopped | None = None
    by_slug = False
    try:
        stopped = _first_read(client, base, roaster.host, listing, raw)
        sizes.read(client, base, roaster.host, raw)  # before the rest: that is one request per product
        if listing.query_dropped:
            by_slug, n = True, len(raw)
            stopped = _rest_by_slug(client, base, roaster.host, raw, listing.total)
            if stopped is None or not stopped.refused:
                sizes.read(client, base, roaster.host, raw[n:])
        if stopped:
            raise stopped
    except FetchError as e:
        if not _kept(e, stopped, by_slug):
            raise
        # Only products read whole: listed, with every size priced or known gone. The rest stay as they were.
        sizes.share(raw)
        done = [sizes.parse(p, roaster) for p in raw if sizes.whole(p)]
        raise PartialCatalog(f"{roaster.host}: {e} ({len(done)} of {len(raw)}+ products read)", done) from e
    items = [sizes.parse(p, roaster) for p in raw]
    read = len({str(p.get("id")) for p in raw})
    if listing.total is not None and read != listing.total:
        # The store counts the query's products itself (X-WP-Total, docs/apis/store-api/README.md "Pagination"): a
        # read that differs ended early or ran into a changing catalog, so it is never the whole catalog.
        raise PartialCatalog(f"{roaster.host}: {read} products read, X-WP-Total says {listing.total}", items)
    return items
