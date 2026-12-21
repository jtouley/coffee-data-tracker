"""Shared test helpers, moved unchanged from test_sources.py so other test modules don't import a test module."""

from datetime import UTC, datetime

NOW = datetime(2026, 11, 1, tzinfo=UTC)


def place(d, name, tags=("cafe",), roast=False, at=NOW, source="overture-2026-10"):
    return {"added_at": at, "source": source, "roaster_id": d, "name": name, "city": "Portland", "state": "OR",
            "website": f"https://{d}/", "locations": 1, "confidence": 0.9, "tags": list(tags),
            "roast_in_name": roast}  # fmt: skip
