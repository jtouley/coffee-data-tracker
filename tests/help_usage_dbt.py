"""Shared usage dbt test setup."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from coffeedata import geo

FIRST = date(2026, 9, 7)  # a Monday; the synthetic traffic runs 8 weeks from here
CANARY_TOWN = "Canary Gulch"  # an invented town in the test geo file, too small for the city table
GEO_RANGES = [
    ("192.0.2.0", "192.0.2.255", "US", "Colorado", "Boulder"),
    ("198.51.100.0", "198.51.100.127", "US", "Colorado", "Denver (Five Points)"),
    ("198.51.100.128", "198.51.100.255", "US", "Colorado", "Denver"),
    # a /24 split between two cities: its events are only ever Colorado
    ("100.64.0.0", "100.64.0.127", "US", "Colorado", "Denver"),
    ("100.64.0.128", "100.64.0.255", "US", "Colorado", "Aurora"),
    ("203.0.113.0", "203.0.113.255", "US", "Colorado", CANARY_TOWN),
    ("2001:db8::", "2001:db8:ff:ffff:ffff:ffff:ffff:ffff", "US", "Oregon", "Portland"),
]
GEO_CITIES = [
    ("US", "Colorado", "denver", 715_000),
    ("US", "Colorado", "boulder", 108_000),
    ("US", "Colorado", "aurora", 390_000),
    ("US", "Oregon", "portland", 650_000),
]


def _event(n: int, day: date, hour: int, event: str, ip: str, **kw) -> dict:
    base = {
        "event_id": f"e{n:06d}",
        "received_at": datetime(day.year, day.month, day.day, hour, tzinfo=UTC),
        "event": event,
        "surface": "catalog",
        "release": "r1",
        "device": "desktop",
        "query": None,
        "cities": [],
        "states": [],
        "origin": None,
        "process": None,
        "state": None,
        "in_stock": None,
        "sort": None,
        "results_n": None,
        "zero_results": None,
        "roaster_id": None,
        "coffee_id": None,
        "rank": None,
        "source": None,
        "referrer_domain": None,
        "utm_source": None,
        "utm_medium": None,
        "utm_campaign": None,
        "ip_prefix": ip,
        "bot": False,
    }
    return base | kw


def write_dataset(root: Path, events: list[dict], reverse: bool = False) -> None:
    """Raw as the collector stores it: events/day=YYYY-MM-DD/batch=<id>.parquet, plus one retried batch (the same
    event ids again) so dedup is exercised."""
    by_day: dict[str, list[dict]] = {}
    for e in events:
        by_day.setdefault(e["received_at"].date().isoformat(), []).append(e)
    for day, rows in sorted(by_day.items(), reverse=reverse):
        folder = root / "events" / f"day={day}"
        folder.mkdir(parents=True, exist_ok=True)
        rows = list(reversed(rows)) if reverse else rows
        pq.write_table(pa.Table.from_pylist(rows), folder / "batch=a.parquet")
    retry = events[:3]
    pq.write_table(
        pa.Table.from_pylist(retry), root / "events" / f"day={FIRST.isoformat()}" / "batch=retry.parquet"
    )
    # a copy of the first event received an hour earlier, in a batch of its own: dedup keeps the earliest
    early = events[0] | {"received_at": events[0]["received_at"] - timedelta(hours=1)}
    pq.write_table(
        pa.Table.from_pylist([early]), root / "events" / f"day={FIRST.isoformat()}" / "batch=early.parquet"
    )


def write_geo(root: Path, lock_path: Path, ranges=GEO_RANGES, cities=GEO_CITIES) -> dict:
    """A tiny geo database in the dataset's geo/ folder, prepared in the same shape as geo.py's, and its lock."""
    (root / "geo").mkdir(parents=True, exist_ok=True)
    rows = sorted((geo.to_hex(a), geo.to_hex(b), c, r, t) for a, b, c, r, t in ranges)
    pq.write_table(pa.Table.from_pylist(
        [dict(zip(geo.RANGE_SCHEMA.names, r, strict=True)) for r in rows], schema=geo.RANGE_SCHEMA),
        root / "geo/dbip-test.parquet")  # fmt: skip
    pq.write_table(pa.Table.from_pylist(
        [dict(zip(geo.CITY_SCHEMA.names, r, strict=True)) for r in cities], schema=geo.CITY_SCHEMA),
        root / "geo/cities-test.parquet")  # fmt: skip
    entries = {
        geo.DBIP: {"file": "geo/dbip-test.parquet", "release": "2026-11-01",
                   "sha256": geo.sha256(root / "geo/dbip-test.parquet")},
        geo.CITIES: {"file": "geo/cities-test.parquet", "release": "2026-11-13",
                     "sha256": geo.sha256(root / "geo/cities-test.parquet")},
    }  # fmt: skip
    lock_path.write_text(geo.render_lock(entries))
    return entries
