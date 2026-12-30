"""Whose coffee a shop sells: the first page of its product list, one request a shop (README.md, "Whose name").

    python product_check.py IN.jsonl OUT.jsonl

IN has one place a line: id, domain, host (where the site ended up) and platform (shopify or woocommerce), as
site_check.py found them. OUT gets the products as the screen stores them. Requests go through the screen's polite
client: robots.txt first, one a second per host, Shopify's shared budget, our own user agent, and no retry.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

from coffeedata import discover, screen
from coffeedata.http import Blocked, DeadlineReached, PoliteClient, RobotsUnavailable
from coffeedata.models import Roaster

MAX_REQUESTS = 3  # robots.txt, the page, and one redirect
MAX_BYTES = 20_000_000
BODY_CHARS = 600
PAUSE_S = 1.0  # between shops, so a site_check.py run beside this one still leaves Shopify's budget whole


def read(c: PoliteClient, place: dict) -> dict:
    """One shop's record: why nothing was read, or its products."""
    rec: dict = {"id": place["id"], "outcome": "read", "products": []}
    host, platform = place["host"], place["platform"]
    size = screen.PAGE_SIZES[platform][0]
    c.max_requests = MAX_REQUESTS
    with c.track() as stats:
        try:
            data, r = discover._api(c.for_platform(platform), host, platform, size, strict=True)
            if data is None or r is None:
                rec["outcome"] = f"http_{r.status_code}" if r is not None else "unreachable"
            else:
                shop = Roaster(roaster_id=place["domain"], name="", host=host, platform=platform)
                rec["on_page"], rec["products"] = screen._parse(platform, data, r, shop)
        except (Blocked, RobotsUnavailable):
            rec["outcome"] = "refused"
        except httpx.TimeoutException:
            rec["outcome"] = "timeout"
        except DeadlineReached:
            rec["outcome"] = "request_cap"
        except Exception as e:  # noqa: BLE001 - one odd shop must not end the run
            rec["outcome"] = f"error:{type(e).__name__}"
    for p in rec["products"]:
        p["body_text"] = p["body_text"][:BODY_CHARS]
    rec["requests"] = stats.requests
    return rec


def main(argv: list[str], pause: float = PAUSE_S) -> None:
    if len(argv) != 2:
        sys.exit("usage: product_check.py IN.jsonl OUT.jsonl")
    places = [json.loads(x) for x in Path(argv[0]).read_text().splitlines() if x.strip()]
    with screen.client(retries=1, max_response_bytes=MAX_BYTES) as c, Path(argv[1]).open("w") as out:
        for place in places:
            out.write(json.dumps(read(c, place)) + "\n")
            out.flush()
            time.sleep(pause)
    print(f"asked {len(places)} shops")


if __name__ == "__main__":
    main(sys.argv[1:])
