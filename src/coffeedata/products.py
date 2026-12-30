"""The build's view of a product version, shared so the build, the enrichment job and the registry decide alike.

dbt's int_products runs these over int_product_rule_inputs in the build; the post-load enrichment job (enrich.py)
runs them over raw snapshots to pick Claude's candidates; registry.count_last_ok uses them to tell an active roaster
from one with no coffee. Nothing at crawl time classifies or extracts (ELT): ingestion only loads raw rows.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from functools import cache
from html.entities import html5
from typing import Any

from . import classify, extract
from .classify import KeywordFilter
from .models import CatalogItem, Enrichment, Variant

# The product-version key: everything the classifier and the extraction rules read. The same expression as
# dbt's product_input_hash macro (dbt/macros/products.sql), over a snapshots row aliased `s`.
INPUT_HASH_SQL = (
    "md5(to_json(struct_pack({s}.title, {s}.product_type, {s}.tags, {s}.body_hash, "
    "grams := list_transform({s}.variants, lambda v: v.grams))))"
)


def input_hash_sql(alias: str = "s") -> str:
    return INPUT_HASH_SQL.format(s=alias)


# An HTML character reference that ends in ';', as the build's macro decode_html_entities reads one.
_REFERENCE = re.compile(r"&(?:#(?:[0-9]+|[xX][0-9a-fA-F]+)|([A-Za-z][A-Za-z0-9]*));")


def _character(ref: re.Match) -> str:
    if name := ref[1]:
        return html5.get(name + ";", ref[0])  # html.unescape would read "&notes;" as "¬es;"
    try:
        return html.unescape(ref[0])
    except ValueError:  # more digits than Python reads: past the last character, as "&#9999999;" is
        return "\ufffd"


def decoded(text: str) -> str:
    """`text` with its HTML character references decoded, until none is left: some stores send their tags escaped, some
    twice. So it says the same of a tag as the lake has it and of one that the build has decoded already, and every
    reader decides alike (tests/test_html_entities.py)."""
    while "&" in text and (once := _REFERENCE.sub(_character, text)) != text:
        text = once
    return text


def decoded_tags(tags: Sequence[str] | None) -> list[str]:
    return [decoded(t) for t in tags or []]


def item(title, product_type, tags, grams, body_hash, body_text) -> CatalogItem:
    """A product version as the rules read it, from the lake's raw tags or the build's decoded ones."""
    return CatalogItem(
        roaster_id="",
        product_id="",
        handle="",
        url="",
        title=title or "",
        platform="",
        product_type=product_type or "",
        tags=decoded_tags(tags),
        variants=[Variant(variant_id=str(i), grams=g) for i, g in enumerate(grams or [])],
        body_hash=body_hash or "",
        body_text=body_text or "",
    )


Filters = Sequence[KeywordFilter]


def decide(it: CatalogItem, label: str | None, filters: Filters = ()) -> tuple[bool, str]:
    """(is_coffee, classified_by): Claude's stored verdict where there is one, unless the rules or the owner's
    keyword filters (`filters`) exclude the product outright; otherwise the rules."""
    is_coffee, by, _ = decide_why(it, label, filters)
    return is_coffee, by


def decide_why(it: CatalogItem, label: str | None, filters: Filters = ()) -> tuple[bool, str, str]:
    """decide's answer and why: verdict:<label> when Claude's verdict decided, else the rule that did
    (classify.decision: excluded:<rule>, excluded:keyword:<field>:<phrase>, a named rule, or signals:<n>). The
    reason only explains the answer."""
    exclusion = classify.exclusion(it, filters)
    if label in ("coffee", "not_coffee") and exclusion is None:
        return label == "coffee", "claude", f"verdict:{label}"
    is_coffee, why = classify.decision(it, exclusion)  # the exclusions ran once, above
    return is_coffee, "rules", why


def rules(it: CatalogItem, label: str | None, filters: Filters = ()) -> Enrichment | None:
    """The rule-based attributes of a coffee (None if it isn't one): what int_products shows, and the base Claude
    enrichment builds on."""
    return extract.rules(it) if decide(it, label, filters)[0] else None


def needs_claude(it: CatalogItem, label: str | None, filters: Filters = ()) -> Enrichment | None:
    """The rules' attributes when they leave a coffee incompletely described (extract.needs_llm), else None."""
    e = rules(it, label, filters)
    return e if e is not None and extract.needs_llm(e) else None


# --- rows of the build's tables: dbt's own models of these names call them (covenant.yaml, transforms) ------------

# What int_products shows of the rules' attributes.
_ATTRIBUTES = tuple(f for f in Enrichment.model_fields if f not in ("method", "body_hash"))


def _item_of(r: dict[str, Any]) -> CatalogItem:
    return item(r["title"], r["product_type"], r["tags"], r["grams"], r["body_hash"], r["body_text"])


@cache
def _parsed(filters: tuple[tuple[str, str], ...]) -> tuple[KeywordFilter, ...]:
    return classify.keyword_filters({"phrase": p, "field": f} for p, f in filters)


def _filters(r: dict[str, Any], which: str) -> tuple[KeywordFilter, ...]:
    return _parsed(tuple((f["phrase"], f["field"]) for f in r["filters"] if f[which]))


def classified(r: dict[str, Any]) -> dict[str, Any]:
    """int_products: whether a product version is coffee, why, and its attributes by the rules. The owner's filters
    of this build (`applies`) decide it, and those of the served one (`baseline`) say what is new about that."""
    it, label, filters = _item_of(r), r["verdict"], _filters(r, "applies")
    is_coffee, by, reason = decide_why(it, label, filters)
    keyword = reason.removeprefix("excluded:") if reason.startswith("excluded:keyword:") else None
    was = classify.keyword_match(it, _filters(r, "baseline")) if classify.exclusion(it) is None else None
    e = extract.rules(it) if is_coffee else None
    return {
        "is_coffee": is_coffee,
        "classified_by": by,
        "verdict_model": r["verdict_model"] if by == "claude" else None,
        "reason": reason,
        "prefilter": keyword,
        "prefilter_new": keyword is not None and was is None,
        "prefilter_restored": keyword is None and was is not None,
        "baseline_prefilter": was.name if was is not None else None,
        "unfiltered_is_coffee": decide_why(it, label)[0] if keyword or was else is_coffee,
        "is_wholesale": classify.is_wholesale(it),
        "clean_title": it.title,
        **{a: getattr(e, a, None) for a in _ATTRIBUTES},
        "needs_llm": extract.needs_llm(e) if e else None,
    }


def coffee_by_crawl_rule(r: dict[str, Any]) -> dict[str, Any]:
    """int_crawl_rule_coffees: the rules alone, as the crawl counted before ELT (no stored verdict)."""
    return {"is_coffee": classify.is_coffee(_item_of(r))}
