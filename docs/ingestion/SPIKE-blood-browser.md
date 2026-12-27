# Spike: would Blood Browser beat our crawler?

**No, not as a replacement, and not yet as an extra.** It is a fast, light browser and it does read product pages
our crawler can't. But most of our catalog comes from store APIs that need no browser, it doesn't obey robots.txt,
and it is days old. First find out how many stores it would actually help (see "Next").

Tested 2026-12-27: [Blood Browser](https://github.com/context-dot-dev/blood-browser) v0.1.10, Linux x64
(`blood-browser-linux-x64.gz`, SHA-256 `ca9978631a81d82d1b215e20eb1fd1a107f9c2c6b62b557aa9a5fa0f0bb3935f`, matched against the
release's own list). Nothing in the crawler changed.

## Where it could fit

| Connector | How we read it today | Would a browser help? |
|---|---|---|
| Shopify, WooCommerce, Square Online, Squarespace | The store's JSON: many products per request | No. Slower, more requests, less exact data |
| Generic (everything else) | Product pages from the sitemap, read from schema.org `Product` JSON-LD in the HTML | Only when a page adds that JSON-LD with JavaScript |

A browser doesn't help a generic store whose product pages we never find, for example one with no sitemap or no
product-looking addresses in it. Our crawl log suggests that is the more common reason a generic store comes back
empty.

## How it was tested

The browser ran in a container with loopback only: no internet, no secrets, read-only, no privileges. A local
server played the stores and logged every request. **No roaster or importer site was fetched.** The pages were ten
made-up product pages, two of our test fixtures, and copies of two public scraping-practice pages (web-scraping.dev
and quotes.toscrape.com). Our own parser judged the HTML from our plain request, from Blood and from Chromium.

So this shows what the browser can do, not how many real stores it would fix.

## Does it find more products?

| Page | Today | Blood | Chromium |
|---|---|---|---|
| JSON-LD in the HTML (made-up, Wix fixture, web-scraping.dev) | yes | yes | yes |
| JSON-LD added by an inline script, a fetch, or a JS module | no | yes | yes |
| React 19 and Vue 3 apps | no | yes | yes |
| JSON-LD added after a 2-second timer | no | only with an added delay | yes, with a 2.2 s wait |
| JSON-LD added on scroll | no | only with a scroll action and delay | not tried with a scroll |
| Price only in the page text, or only in microdata | no | no | no |

Where Blood and Chromium both found a product, our parser got the same title, sizes, prices and stock from each.
Blood gave the same answer on both of its runs. The last row needs a new parser, not a browser; microdata could be
read from the HTML we already download.

## What it costs

40 pages one after another, three runs, middle value. The server was local, so this leaves out network time.

| | Time per page | Peak memory | Requests per page |
|---|---|---|---|
| Today (plain request and our parser), made-up store page | 8 ms | 37 MB | 1 |
| Blood, same page | 23 ms | 27 MB | 13 |
| Blood, same page, images, styles and fonts blocked | 16 ms | 22 MB | 9 |
| Chromium, same page | 103 ms | 332 MB | 25 |
| Blood, web-scraping.dev copy | 27 ms | 37 MB | 9 |
| Chromium, web-scraping.dev copy | 114 ms | 342 MB | 17 |

It is about 4 times faster than Chromium here, on about a tenth of the memory. **Requests are the real cost.** We
leave at least 1 second between requests to a store, so 9 to 13 requests take at least 8 to 12 seconds a page, and
the store is asked 9 to 13 times as often.

## Does it keep our crawl rules?

Not by itself. Each row was seen in the server's log or the browser's output.

| Our rule | What it did |
|---|---|
| Obey robots.txt | Never asked for it. Loaded a disallowed page and a disallowed script |
| Truthful user agent | Its default starts like Chrome's and ends in `blood-browser/0.1`. `-A` set ours on every request |
| Stay on the store's site | Followed HTTP, JavaScript and meta-refresh redirects to another site |
| Read only | Ran the page's own scripts, which sent a tracking beacon and a POST to the cart |
| Never reach private addresses | A page's script reached a server on 127.0.0.1 |
| Stop on a refusal | Command line: 403, 429, 503 and a 202 challenge all exit 0 like a normal page. `--json` gives the status, but the output seen had no `Retry-After` |
| Never store a cut-off page as whole | Command line: a page that timed out half-read exits 0, with a warning on stderr. `--json` puts it in `notes` |

It handled the hostile pages well: an endless loop (the slowest, about 5 seconds), a script that eats memory,
60,000 nested tags, a 300 MB page (refused as too large) and a dropped connection all ended on their own, and none
took the container down.

## How mature is it?

- The first npm release was on 2026-12-25, and there were nine by 2026-12-27.
- Its own docs call it pre-alpha, say nobody has audited it (its TLS code included), and advise against opening
  untrusted pages on a machine with secrets. Our crawl jobs hold credentials.
- It is MIT-licensed, and it says it doesn't hide from bot checks, which suits our rules.

## Next

1. **Count the need first.** For each generic store, have the crawler record how many product addresses it found and
   how many of those pages had no `Product` data. It already downloads those pages, so stores get no extra requests.
2. **Fix the cheaper causes** that count shows: finding product pages without a sitemap, and reading microdata.
3. **Look at a browser again only if** many stores turn out to need JavaScript. It would then have to:
   - run in its own job with no secrets;
   - send every request through a proxy of ours that applies robots.txt, spacing, the site limit and private-address
     checks;
   - block everything but the page, its scripts and their data;
   - treat a non-200 status or any `notes` as a failed or partial read.

   Compare it with Chromium then: slower and heavier, but mature. Any test on real stores needs the owner's approval.
