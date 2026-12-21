"""Shared test helpers, moved unchanged from test_admin_sources.py so other test modules don't import a test module."""

from datetime import UTC, datetime

RUN1, RUN2 = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)
