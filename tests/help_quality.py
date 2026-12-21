"""Shared test helpers, moved unchanged from test_quality.py so other test modules don't import a test module."""

from datetime import UTC, date, datetime, timedelta

from .lakehelp import build_rows


def _passing_builds(lake, metrics: list[dict], first: str = "2026-09-07"):
    """One passing build per weekly run from `first` on, recording each dict of metrics."""
    for i, m in enumerate(metrics):
        d = date.fromisoformat(first) + timedelta(weeks=i)
        b, now = f"h{d:%m%d}", datetime(d.year, d.month, d.day, 20, tzinfo=UTC)
        lake.write("builds", f"builds/run_date={d}/build={b}.parquet", build_rows(
            b, str(d),
            {"kind": "build", "unique_id": "build", "status": "pass"},
            *({"kind": "metric", "unique_id": k, "value": float(v)} for k, v in m.items()),
            built_at=now,
        ))  # fmt: skip
