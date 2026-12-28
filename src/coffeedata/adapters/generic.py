"""Fallback for any platform: product pages from sitemap.xml, parsed via schema.org Product JSON-LD."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from urllib.parse import urlparse, urlsplit

import httpx

from ..http import (
    Blocked,
    DeadlineReached,
    FetchError,
    PartialCatalog,
    PoliteClient,
    block_status,
    challenge_error,
)
from ..models import CatalogItem, Roaster, Variant, currency_code, parse_grams, payload_hash
from ..netguard import on_site
from ..sitemap import sitemap_urls
from ..text import html_to_text, scrub_surrogates, to_float

# Shopify/Woo /product(s)/x, Wix /product-page/x, Square Online /product/x/ID, BigCommerce /x/ under /shop/.
_PRODUCTISH = re.compile(
    r"/(product-page|products?|shop|store|coffees?|beans|items?|p)/[^/]+(/[A-Za-z0-9]{6,})?/?$", re.I
)
_LANGUAGE = re.compile(r"[a-z]{2}([-_][a-z]{2})?", re.I)  # /en/product/x, /pt-br/product/x
_LD = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)


_BEANY = re.compile(
    r"coffee|roast|blend|espresso|decaf|origin|bean|natural|washed|honey|"
    r"ethiopia|colombia|kenya|guatemala|brazil|peru|honduras|mexico|sumatra|rwanda|burundi",
    re.I,
)
_MERCHY = re.compile(
    r"mug|shirt|tee|hat|cap|sticker|tumbler|hoodie|gift|card|grinder|filter|subscription", re.I
)


def product_urls(urls: list[str]) -> list[str]:
    """Every product-looking URL, bean-looking slugs first and merch-looking slugs last. No cap: the old MAX_PAGES = 80
    read a different 80 of a larger catalog each week, unmarked (dq-audit 2026-11-02)."""
    prods = [u for u in urls if _PRODUCTISH.search(urlparse(u).path)]
    rank = lambda u: (bool(_MERCHY.search(u)), not _BEANY.search(urlparse(u).path))  # noqa: E731
    return sorted(prods, key=rank)


def _walk(node: object):
    if isinstance(node, list):
        for n in node:
            yield from _walk(n)
    elif isinstance(node, dict):
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if "Product" in types:
            yield node
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in node:
                yield from _walk(node[key])


def jsonld_products(html: str) -> list[dict]:
    out = []
    for block in _LD.findall(html):
        try:
            out.extend(_walk(scrub_surrogates(json.loads(block.strip()))))
        except ValueError:
            continue
    return out


def _price_currency(offer: dict, default: str | None = None) -> str | None:
    """An offer's currency as stated: schema.org's `priceCurrency`, "The currency of the price ... Use standard
    formats: ISO 4217 currency format" (https://schema.org/priceCurrency), on the Offer itself, else on its
    `priceSpecification` (a PriceSpecification also takes priceCurrency), else on the AggregateOffer that holds it
    (default)."""
    if (own := currency_code(offer.get("priceCurrency"))) is not None:
        return own
    spec = offer.get("priceSpecification")
    for s in spec if isinstance(spec, list) else [spec]:
        if isinstance(s, dict) and (c := currency_code(s.get("priceCurrency"))) is not None:
            return c
    return default


def parse_jsonld(p: dict, url: str, roaster: Roaster) -> CatalogItem:
    offers = p.get("offers") or []
    outer: str | None = None  # an AggregateOffer's own priceCurrency, for offers inside it that state none
    if isinstance(offers, dict):
        outer = _price_currency(offers)
        offers = offers.get("offers") or [offers]
    variants, seen = [], set()
    for i, o in enumerate(o for o in offers if isinstance(o, dict)):
        title = str(o.get("name") or o.get("sku") or "")
        avail = str(o.get("availability") or "")
        vid = str(o.get("sku") or i)
        if (
            vid in seen
        ):  # some stores repeat one SKU across every offer; variant ids must be unique per product
            vid = f"{vid}#{i}"
        seen.add(vid)
        variants.append(
            Variant(
                variant_id=vid,
                title=title,
                price_usd=to_float(o.get("price") or o.get("lowPrice")),
                grams=parse_grams(title) or parse_grams(str(p.get("name"))),
                available=("InStock" in avail) if avail else None,
                currency=_price_currency(o, outer),
            )
        )
    image = p.get("image")
    if isinstance(image, list):
        image = image[0] if image else None
    if isinstance(image, dict):
        image = image.get("url")
    handle = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    pid = str(p.get("productID") or p.get("sku") or hashlib.sha1(url.encode()).hexdigest()[:12])
    return CatalogItem(
        roaster_id=roaster.roaster_id,
        product_id=pid,
        handle=handle,
        url=url,
        title=html_to_text(str(p.get("name") or handle)),
        platform="generic",
        product_type=str(p.get("category") or ""),
        image=image,
        variants=variants,
        body_text=html_to_text(str(p.get("description") or "")),
        payload_hash=payload_hash(p),
    )


# The most product pages one fetch reads: about 40 times the largest generic catalog read so far (533 products). A
# store past it is stored as partial (its other products kept listed), never cut silently.
MAX_PRODUCT_PAGES = 20_000
# The most failed product page URLs a partial fetch's reason names; it always counts them all.
MAX_FAILED_URLS_NAMED = 5


def _partial_reason(failed: list[str], unread: list[str]) -> str:
    parts = []
    if failed:
        named = "; ".join(failed[:MAX_FAILED_URLS_NAMED])
        more = (
            f"; and {len(failed) - MAX_FAILED_URLS_NAMED} more" if len(failed) > MAX_FAILED_URLS_NAMED else ""
        )
        parts.append(f"{len(failed)} product pages failed: {named}{more}")
    if unread:
        parts.append(f"{len(unread)} sub-sitemaps unread: {'; '.join(unread)}")
    return "; ".join(parts)


def fetch(client: PoliteClient, roaster: Roaster) -> list[CatalogItem]:
    """A store's catalog from its sitemap's product pages (schema.org JSON-LD)."""
    return read_pages(client, roaster)


def page_item(html: str, url: str, roaster: Roaster) -> CatalogItem | None:
    """A product page's own product, from its first JSON-LD Product (later blocks are related products); None when it
    has none."""
    for p in jsonld_products(html)[:1]:
        return parse_jsonld(p, url, roaster)
    return None


class _Pages:
    """The sitemap's pages to read, in order: product_urls, then those beside each product found (add_siblings)."""

    def __init__(self, listed: list[str]) -> None:
        self.listed = listed
        self.urls = product_urls(listed)
        self._bases: list[list[str]] = []

    def add_siblings(self, url: str) -> None:
        """Adds the sitemap's other pages under the same base as a product's page `url`: a store can name its product
        pages anything (`/roasts/<name>/`), which product_urls knows only by a word in some of them. The base is the
        first part of the path, after a language code; a page at the root has none."""
        parts = _path_parts(url)
        base = parts[: 2 if _LANGUAGE.fullmatch(parts[0]) else 1]
        if len(parts) <= len(base) or base in self._bases:
            return
        self._bases.append(base)
        known = set(self.urls)
        self.urls += [u for u in self.listed if u not in known and _path_parts(u)[: len(base)] == base]


def _path_parts(url: str) -> list[str]:
    return urlsplit(url).path.strip("/").split("/")


class _Unread:
    """The product pages that couldn't be read, "url (why)", and how many of them robots.txt disallows."""

    def __init__(self) -> None:
        self.failed: list[str] = []
        self.disallowed = 0

    def html(self, client: PoliteClient, url: str, refusals: tuple[int, ...]) -> str | None:
        """The page, or None: noted here, or gone (404, 410). A pause, a challenge, a status in `refusals` or the
        deadline raises."""
        try:
            r = client.get(url)
        except DeadlineReached:
            raise
        except (Blocked, httpx.HTTPError) as e:
            if status := block_status(e):  # a pause: stop asking now, and the store is deferred (ingest.run)
                raise FetchError(f"HTTP {status} {url}", status=status) from e
            why = (
                f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
            )
            self.failed.append(f"{url} ({why})")
            self.disallowed += isinstance(e, Blocked)
            return None
        if err := challenge_error(r, url):
            # an edge's challenge (a 202, or a challenge header): a refusal, like a block, never a failed page
            raise err
        if r.status_code in refusals:
            raise FetchError(f"HTTP {r.status_code} {url}", status=r.status_code)
        if r.status_code not in (
            200,
            404,
            410,
        ):  # those two: a product that's gone is delisted, not unreadable
            self.failed.append(f"{url} (HTTP {r.status_code})")
        return r.text if r.status_code == 200 else None


def _follow_up(
    url: str,
    item: CatalogItem | None,
    page: str,
    pages: _Pages,
    skipped: _Unread,
    other_page: Callable[[str], bool],
) -> None:
    """After a page read with `other_page` given (read_pages): the pages beside a product's are read too, and a page
    that gave no product and doesn't say it is another kind of page is unread."""
    if item is not None:
        pages.add_siblings(url)
    elif not other_page(page):
        skipped.failed.append(f"{url} (no product on the page)")


def _incomplete(
    host: str, pages: _Unread, unread: list[str], items: list[CatalogItem]
) -> FetchError | PartialCatalog:
    """A product page or a sub-sitemap that couldn't be read: the products on it would look delisted, so the products
    read are stored as partial (kept listed, never delisted), and the rest of the catalog isn't lost. Nothing read at
    all is the fetch's error, never an empty catalog."""
    msg = _partial_reason(pages.failed, unread)
    if items:
        return PartialCatalog(msg, items)
    if pages.failed and pages.disallowed == len(pages.failed) and not unread:
        # robots.txt disallows every product page it lists: the store is closed to us, as a robots block
        return Blocked(f"https://{host}/ (robots.txt disallows all {len(pages.failed)} product pages)")
    return FetchError(msg)


def read_pages(
    client: PoliteClient,
    roaster: Roaster,
    declared: bool = False,
    parse: Callable[[str, str, Roaster], CatalogItem | None] = page_item,
    refusals: tuple[int, ...] = (),
    other_page: Callable[[str], bool] | None = None,
) -> list[CatalogItem]:
    """The catalog from the sitemap's product pages, each page's JSON-LD (also woocommerce.fetch's, for a store whose
    robots.txt disallows the Store API). declared: also try the sitemaps robots.txt names when /sitemap.xml is a 404
    (sitemap.sitemap_urls): only that fallback asks for it; every generic store reads /sitemap.xml alone. parse: what
    a page's product is (html, url, roaster): page_item, or woocommerce.parse_page, which keeps the Store API's ids.
    refusals: statuses (the fallback's 401 and 403) that stop the whole read at the first page answering one, as a pause
    or a challenge does, instead of counting that page as unread and asking for the next.
    other_page: whether a page's HTML says it is no product page (woocommerce.is_other_page). When given, a page that
    gives no product and doesn't say that is counted as unread, and every sitemap page under the same base as a
    product's page is read too, however it is named (_Pages.add_siblings)."""
    items: dict[str, CatalogItem] = {}
    skipped = _Unread()
    # The sitemap is the only list of product pages: one it can't read (a block, a 5xx, or a file over the protocol's
    # 50 MB, sitemap.SITEMAP_MAX_BYTES) fails the fetch, never an empty catalog. A sub-sitemap it couldn't read
    # (`unread`) leaves the list incomplete: the products read are stored as partial, never as the whole catalog.
    unread: list[str] = []
    # Only pages on the store's own site (sitemap_urls keeps those: netguard.on_site), checked again here.
    listed = [
        u
        for u in sitemap_urls(client, roaster.host, unread, declared=declared)
        if on_site(urlsplit(u).hostname, roaster.host)
    ]
    pages = _Pages(listed)
    urls = pages.urls
    # Every product page is read up to MAX_PRODUCT_PAGES, and no giving up after the first pages without Product
    # markup (the old GIVE_UP_AFTER = 10 stored the rest of the catalog as empty). The run's deadline or the cap
    # stops it: partial.
    for n, url in enumerate(urls):  # urls grows as products are found (add_siblings)
        if n == MAX_PRODUCT_PAGES:
            unread.append(f"{len(urls) - n} product pages past the cap of {MAX_PRODUCT_PAGES}")
            break
        try:
            page = skipped.html(client, url, refusals)
        except DeadlineReached as e:
            why = "; ".join(filter(None, [str(e), _partial_reason(skipped.failed, unread)]))
            raise PartialCatalog(
                f"{why} ({n} of {len(urls)} product pages read)", list(items.values())
            ) from e
        if page is None:
            continue
        if (item := parse(page, url, roaster)) is not None:
            items.setdefault(item.product_id, item)
        if other_page is not None:
            _follow_up(url, item, page, pages, skipped, other_page)
    if skipped.failed or unread:
        raise _incomplete(roaster.host, skipped, unread, list(items.values()))
    if not items and urls and other_page:
        raise FetchError(f"none of the {len(urls)} pages of its sitemap read has a product")
    return list(items.values())
