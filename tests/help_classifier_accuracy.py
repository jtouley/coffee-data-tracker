"""Shared classifier accuracy test setup."""

from coffeedata.models import CatalogItem, Variant


def _item(r):
    return CatalogItem(
        roaster_id="",
        product_id="",
        handle="",
        url="",
        title=r["title"],
        platform="",
        product_type=r["product_type"],
        tags=r["tags"],
        variants=[Variant(variant_id=str(i), grams=g) for i, g in enumerate(r["grams"] or [])],
        body_text=r["body"],
    )
