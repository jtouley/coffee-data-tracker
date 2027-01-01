"""Shared crashguard test setup."""

from coffeedata.models import CatalogItem, Roaster


def _item(r: Roaster) -> CatalogItem:
    return CatalogItem(
        roaster_id=r.roaster_id,
        product_id="1",
        handle="h",
        url="u",
        title="Ethiopia Coffee",
        platform="generic",
    )
