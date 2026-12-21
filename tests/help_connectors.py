"""Shared test helpers, moved unchanged from test_connectors.py so other test modules don't import a test module."""


def _marts(con) -> dict:
    return {
        "events": sorted(
            con.execute(
                "select run_date, coffee_id, event, price_usd, previous_price_usd from fct_price_event"
            ).fetchall()
        ),
        "coffees": sorted(
            con.execute(
                "select coffee_id, is_listed, in_stock, first_seen, last_seen from dim_coffee"
            ).fetchall()
        ),
        "complete": sorted(
            con.execute(
                "select run_date, roaster_id, attempted, ok, adapter, catalog_ok from run_completeness"
            ).fetchall()
        ),
    }


def _no_fuse_metadata_calls(monkeypatch) -> None:
    """What GCSFuse (Cloud Run's /mnt/staging) refuses: chmod, chown, utime, links and file locks."""
    import fcntl
    import os

    def refuse(*a, **k):
        raise PermissionError(1, "Operation not permitted")

    for name in ("chmod", "fchmod", "lchmod", "chown", "fchown", "lchown", "utime", "link", "symlink"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, refuse)
    for name in ("flock", "lockf"):
        monkeypatch.setattr(fcntl, name, refuse)
