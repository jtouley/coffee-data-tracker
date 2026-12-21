"""Shared test helpers, moved unchanged from test_tf_plan_guard.py so other test modules don't import a test module."""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


SCRIPT = ROOT / "scripts" / "tf_plan_guard.py"


_spec = importlib.util.spec_from_file_location("tf_plan_guard", SCRIPT)


guard = importlib.util.module_from_spec(_spec)


sys.modules["tf_plan_guard"] = guard


_spec.loader.exec_module(guard)


def _forget(address: str, rtype: str, name: str, actions=("forget",), **extra) -> dict:
    return {
        "address": address,
        "type": rtype,
        "name": name,
        "mode": "managed",
        "change": {"actions": list(actions), "before": {}, "after": None, "after_unknown": {}},
        **extra,
    }


# The admin control plane's forgets (src/terraform/admin_control.tf's removed blocks), every instance.
ALLOWED_FORGETS = [
    _forget("google_sql_database_instance.admin", "google_sql_database_instance", "admin"),
    _forget("google_sql_database.admin", "google_sql_database", "admin"),
    _forget("google_sql_user.admin", "google_sql_user", "admin"),
    _forget("google_storage_bucket.admin_state", "google_storage_bucket", "admin_state"),
    _forget("google_storage_bucket.admin_snapshots", "google_storage_bucket", "admin_snapshots"),
    *[
        _forget(
            f'google_storage_bucket_iam_member.{n}["{k}"]', "google_storage_bucket_iam_member", n, index=k
        )
        for n in ("admin_state", "admin_snapshots")
        for k in ("creator", "viewer")
    ],
    _forget(
        "google_storage_bucket_iam_member.ingest_snapshots",
        "google_storage_bucket_iam_member",
        "ingest_snapshots",
    ),
]
