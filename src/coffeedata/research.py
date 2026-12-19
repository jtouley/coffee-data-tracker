"""Dated price notes based exclusively on the public catalog rows of a served release."""

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from statistics import median, quantiles

INDEX = "coffee-price-index"
ESPRESSO = "cost-per-espresso"
ORIGINS = "ethiopia-vs-kenya"
SLUGS = (INDEX, ESPRESSO, ORIGINS)


def money(value: Decimal) -> str:
    return f"${value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}"


def reports(catalog: list[dict]) -> dict[str, dict]:
    prices: dict[str, list[Decimal]] = defaultdict(list)
    roasters: dict[str, set[str]] = defaultdict(set)
    for row in catalog:
        if (
            row["catalog_status"] != "available"
            or row["in_stock"] is not True
            or row["price_per_100g"] is None
        ):
            continue
        price = Decimal(str(row["price_per_100g"]))
        if not price.is_finite() or price <= 0:
            continue
        groups = ["all"]
        if row["origin_country"] in ("Ethiopia", "Kenya"):
            groups.append(row["origin_country"])
        for group in groups:
            prices[group].append(price)
            roasters[group].add(row["roaster_id"])

    def enough(group: str) -> bool:
        return len(prices[group]) >= 30 and len(roasters[group]) >= 5

    if not enough("all"):
        return {}

    def sample(group: str) -> str:
        return f"{len(prices[group]):,} listings from {len(roasters[group]):,} roasters"

    def bars(items: list[tuple[str, Decimal]]) -> list[tuple[str, str, float]]:
        peak = max(value for _, value in items)
        return [(label, money(value), round(float(value / peak) * 100, 2)) for label, value in items]

    low, middle, high = quantiles(prices["all"], n=4, method="inclusive")
    double = middle * 18 / 100
    pages: dict[str, dict] = {
        INDEX: dict(
            title="Coffee price index",
            heading="What does specialty coffee cost?",
            figure=money(middle),
            unit="per 100 g",
            summary=f"The middle half of in-stock listings ranged from {money(low)} to {money(high)} per 100 g.",
            chart="Price per 100 g",
            bars=bars([("25th percentile", low), ("Median", middle), ("75th percentile", high)]),
            detail="The median is the midpoint of this week’s listings. The range spans the 25th to 75th percentiles, calculated by linear interpolation. The mix of coffees changes each week, so changes in the median can reflect changes in selection.",
            sample=sample("all"),
        ),
        ESPRESSO: dict(
            title="Cost per espresso",
            heading="How much does a double espresso cost at home?",
            figure=money(double),
            unit="for an 18 g dose",
            summary=f"At the catalog median of {money(middle)} per 100 g, a daily double uses {money(double * 30)} in beans over 30 days.",
            chart="Bean cost by dose",
            bars=bars([(f"{grams} g", middle * grams / 100) for grams in (16, 18, 20, 22)]),
            detail="Multiply the unrounded median price per 100 g by the dry dose in grams and divide by 100. Round only the final cost. This estimate excludes milk, shipping, equipment and coffee lost while dialing in.",
            sample=sample("all"),
            mills=int(middle * 1000),
        ),
    }
    if enough("Ethiopia") and enough("Kenya"):
        first, second = (median(prices[country]) for country in ("Ethiopia", "Kenya"))
        pages[ORIGINS] = dict(
            title="Ethiopia vs Kenya coffee prices",
            heading="How do Ethiopian and Kenyan coffee prices compare?",
            figure=money(abs(second - first)),
            unit="median gap per 100 g",
            summary=f"Coffee labeled Ethiopia had a median price of {money(first)} per 100 g. For Kenya it was {money(second)}.",
            chart="Median price per 100 g",
            bars=bars([("Ethiopia", first), ("Kenya", second)]),
            detail="We group listings by the catalog’s origin label and compare the two medians. Different roasters, varieties, processing methods and bag sizes can all affect the gap. The comparison cannot isolate the effect of origin.",
            sample=f"Ethiopia had {sample('Ethiopia')}. Kenya had {sample('Kenya')}",
        )
    return pages
