"""Shared test helpers, moved unchanged from test_screen_rules.py so other test modules don't import a test module."""

from __future__ import annotations

from coffeedata import screen_rules as sr

KNOWN = sr.KnownRoasters(
    ["Stumptown Coffee Roasters", "Counter Culture Coffee", "Onyx Coffee Lab", "Single Origin Coffee Co"]
)


ORIGINS = ["Ethiopia", "Colombia", "Guatemala", "Kenya", "Peru", "Honduras", "Brazil", "Rwanda"]


def coffee(
    i: int, vendor: str = "", title: str | None = None, sizes=((340, "12 oz"), (907, "2 lb")), **kw
) -> dict:
    origin = ORIGINS[i % len(ORIGINS)]
    return {
        "product_id": str(i), "handle": f"coffee-{i}", "title": title or f"{origin} Single Origin Coffee",
        "vendor": vendor, "product_type": "Coffee", "tags": ["whole bean"],
        "variants": [{"title": t, "grams": g, "price": 18.0 + n, "currency": "USD", "available": True}
                     for n, (g, t) in enumerate(sizes)],
        "body_hash": f"h{i}", "body_text": f"Origin: {origin}. Roast: Light. Tasting notes: peach, jasmine.",
    } | kw  # fmt: skip
