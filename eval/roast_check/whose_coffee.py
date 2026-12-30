"""Whose name is on the coffee a shop sells: its own, another roaster's, or none (README.md, "Whose name")."""

from __future__ import annotations

import re
import unicodedata

from coffeedata import screen_rules as sr

# Words a business adds to its name, dropped from the end: "Wake Up Coffee Company" and wakeupcoffeeco.com are one.
_ENDINGS = re.compile(
    r"(?:coffees?|roasters?|roasting|roastery|roasts?|company|co|cafe|caffe|house|shop|store|llc|inc|bar|espresso|beans?|"
    r"tea|and|the|usa|us|online)$"
)
PLACEHOLDERS = {"", "mystore", "vendor", "default", "shopify"}  # a brand nobody filled in


def key(name: str) -> str:
    """A name with its accents, punctuation, leading "the" and business words dropped, in one piece."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "", re.sub(r"^the\s+", "", s.replace("&", " and ")))
    while (cut := _ENDINGS.sub("", s)) and cut != s:
        s = cut
    return s


def _stem(domain: str) -> str:
    """The name in an address; a store on a platform's own address goes by its first part."""
    on_platform = domain.count(".") == 2 and domain.endswith(
        (".myshopify.com", ".square.site", ".wixsite.com")
    )
    return domain.split(".")[0] if on_platform else sr.domain_stem(domain)


def coffee_name(p: dict, name: str, domain: str, known: sr.KnownRoasters) -> str | None:
    """own, other or none for one product that is a coffee; None for anything else."""
    sig = sr.product_signals(p, name, domain, known)
    if not sig["named"]:
        return None
    brand = p.get("vendor") or ""
    if sig["own_vendor"] or (key(brand) and key(brand) in {key(name), key(_stem(domain))}):
        return "own"
    if sig["other_roaster"] or re.sub(r"[^a-z0-9]+", "", brand.lower()) not in PLACEHOLDERS:
        return "other"
    return "none"


def whose(products: list[dict], name: str, domain: str, known: sr.KnownRoasters) -> str:
    """The shop's coffee, by the name on at least half of it: "own", "other", else "none"; "no_coffee" without any."""
    got = [w for p in products if (w := coffee_name(p, name, domain, known))]
    if not got:
        return "no_coffee"
    return next((w for w in ("own", "other") if 2 * got.count(w) >= len(got)), "none")
