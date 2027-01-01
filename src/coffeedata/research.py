"""Dated price reports from the served release.

The rows are the ones site.build reads for catalog.json, with two flags the site's own definitions give each of them:
`listed` (site.LISTED) and `single_origin` (site.SINGLE_ORIGIN). Nothing here restates those rules, so a report, an
origin page and the home page can't count different coffees."""

from __future__ import annotations

import shutil
from collections.abc import Container
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from statistics import median, quantiles
from typing import NamedTuple

from jinja2 import Environment

from . import site

INDEX = "coffee-price-index"
ESPRESSO = "cost-per-espresso"
ORIGINS = "ethiopia-vs-kenya"
SLUGS = (INDEX, ESPRESSO, ORIGINS)
# A median is shown only from this many priced coffees and roasters.
MIN_PRICES, MIN_ROASTERS = 30, 5
# Said beside every figure: price_per_100g comes from the bag with the lowest price per gram, so these aren't what a
# regular bag costs (#387).
BASIS = "This uses each coffee’s cheapest bag by weight, often the largest, so a regular bag usually costs more per gram."


def cents(value: Decimal | float) -> Decimal:
    """A price to the cent, half up. The median of an even number of prices can end in half a cent, and a float one
    can miss it by a hair (8.024999999999999), so it is settled first: every page rounds the same median the same way."""
    return Decimal(str(round(value, 6))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money(value: Decimal | float) -> str:
    return f"${cents(value):,}"


class Prices(NamedTuple):
    """The prices of a group of coffees, one per coffee, as Decimals so medians are exact."""

    values: list[Decimal]
    roasters: int

    @property
    def enough(self) -> bool:
        return len(self.values) >= MIN_PRICES and self.roasters >= MIN_ROASTERS

    @property
    def quartiles(self) -> tuple[Decimal, Decimal, Decimal]:
        low, middle, high = quantiles(self.values, n=4, method="inclusive")
        return low, middle, high

    @property
    def sample(self) -> str:
        return f"{len(self.values):,} coffees from {self.roasters:,} roasters"


def prices(rows: list[dict]) -> Prices:
    """The coffees a shopper can buy now (in stock, preorders included) that have a price per 100 g."""
    values, roasters = [], set()
    for row in rows:
        if not (row["listed"] and row["in_stock"]) or row["price_per_100g"] is None:
            continue
        price = Decimal(str(row["price_per_100g"]))
        if price.is_finite() and price > 0:
            values.append(price)
            roasters.add(row["roaster_id"])
    return Prices(values, len(roasters))


def bars(items: list[tuple[str, Decimal]]) -> list[tuple[str, str, float]]:
    """(label, price, percent of the highest) for each bar."""
    peak = max(value for _, value in items)
    return [(label, money(value), round(float(value / peak) * 100, 2)) for label, value in items]


def reports(rows: list[dict]) -> dict[str, dict]:
    everything = prices(rows)
    if not everything.enough:
        return {}
    low, middle, high = everything.quartiles
    double = middle * 18 / 100
    pages: dict[str, dict] = {
        INDEX: dict(
            title="Coffee price index",
            heading="Specialty coffee prices at each coffee’s cheapest bag",
            figure=money(middle),
            unit="median per 100 g",
            summary=f"At each coffee’s cheapest bag by weight, the middle half of coffees in stock ranged from {money(low)} to {money(high)} per 100 g.",
            chart="Price per 100 g",
            bars=bars([("25th percentile", low), ("Median", middle), ("75th percentile", high)]),
            scope="Blends and single origins both count.",
            detail="The median is the midpoint of this week’s coffees. The range spans the 25th to 75th percentiles, calculated by linear interpolation. The mix of coffees changes each week, so changes in the median can reflect changes in selection.",
            sample=everything.sample,
        ),
        ESPRESSO: dict(
            title="Cost per espresso",
            heading="How much does a double espresso cost at home, from the cheapest bag?",
            figure=money(double),
            unit="for an 18 g dose",
            summary=f"At the median of {money(middle)} per 100 g, taking each coffee’s cheapest bag by weight, a daily double uses {money(double * 30)} in beans over 30 days.",
            chart="Bean cost by dose",
            bars=bars([(f"{grams} g", middle * grams / 100) for grams in (16, 18, 20, 22)]),
            scope="Blends and single origins both count.",
            detail="Multiply the unrounded median price per 100 g by the dry dose in grams and divide by 100. Round only the final cost. This estimate excludes milk, shipping, equipment and coffee lost while dialing in.",
            sample=everything.sample,
            mills=int((middle * 1000).quantize(Decimal(1), rounding=ROUND_HALF_UP)),
        ),
    }
    ethiopia, kenya = (
        prices([r for r in rows if r["single_origin"] and r["origin_iso"] == country])
        for country in ("Ethiopia", "Kenya")
    )
    if ethiopia.enough and kenya.enough:
        first, second = median(ethiopia.values), median(kenya.values)
        pages[ORIGINS] = dict(
            title="Ethiopia vs Kenya coffee prices",
            heading="How do Ethiopian and Kenyan coffee prices compare?",
            # The gap between the two prices as shown, so it is always their difference.
            figure=money(abs(cents(second) - cents(first))),
            unit="between the two medians, per 100 g",
            summary=f"At each coffee’s cheapest bag by weight, single-origin Ethiopia coffees had a median price of {money(first)} per 100 g. For Kenya it was {money(second)}. With regular bags the gap could shrink or reverse.",
            chart="Median price per 100 g",
            bars=bars([("Ethiopia", first), ("Kenya", second)]),
            scope="Only single origins count here: blends are left out, even one that names a single country.",
            detail="We group coffees by the origin their roaster states and compare the two medians. Different roasters, varieties, processing methods and bag sizes can all affect the gap. The comparison cannot isolate the effect of origin, and with regular bags the order could change.",
            origins=[("Ethiopia coffee", "origins/ethiopia/"), ("Kenya coffee", "origins/kenya/")],
            sample=f"Ethiopia: {ethiopia.sample}. Kenya: {kenya.sample}",
        )
    return pages


def article(report: dict, url: str, day: str, home: str) -> dict:
    """The report's schema.org Article."""
    return {
        "@context": "https://schema.org/",
        "@type": "Article",
        "headline": report["heading"],
        "description": report["summary"],
        "url": url,
        "dateModified": day,
        "author": {"@type": "Organization", "name": "registry.coffee", "url": home},
        "isBasedOn": f"{home}/catalog/catalog.json",
    }


def write(
    out: Path,
    release: dict,
    rows: list[dict],
    link: dict,
    env: Environment,
    linked: Container[str] = (),
    collector: str | None = None,
) -> dict[str, str]:
    """Write the reports this release supports, and nothing else under research/: a report that no longer has enough
    prices goes, with the links to it. `linked`: the origin pages this build writes (browse.py), so a report links only
    to a page that exists. Returns each page's path and date, for the sitemap."""
    shutil.rmtree(out / "research", ignore_errors=True)
    day = release.get("release_run_date") or ""
    pages = reports(rows) if day and release.get("release_build_id") else {}
    template = env.get_template("research.html")
    dates = {f"research/{slug}/": day for slug in pages}
    nav_pages = {p: day for p in ("origins/", "roasters/") if p in linked} | dates
    nav_research = next((f"research/{s}/" for s in SLUGS if s in pages), "")
    for slug, report in pages.items():
        path = f"research/{slug}/"
        url = f"{link['site']}/{path}"
        html = template.render(
            report=report,
            basis=BASIS,
            day=day,
            url=url,
            site=link["site"],
            root="../../",
            links=link,
            pages=nav_pages,
            nav="research",
            nav_exact=path == nav_research,
            usage=site.usage("research", release, collector),
            origins=[(name, path) for name, path in report.get("origins", ()) if path in linked],
            related={k: v["title"] for k, v in pages.items() if k != slug},
            jsonld=site.jsonld_script(article(report, url, day, link["site"])),
        )
        (out / path).mkdir(parents=True)
        (out / path / "index.html").write_text(site.with_csp(html, collector))
    return dates
