"""Shared test helpers, moved unchanged from test_admin_actions.py so other test modules don't import a test module."""

import json
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from admin.config import Settings
from admin.controlplane import ControlPlane, url_connect
from admin.main import create_app
from admin.store import FileStore
from coffeedata import decisions
from coffeedata.lake import Lake

from .admin_fakes import FakeJobs
from .help_admin import B1, ORIGIN, SECRET, TOKEN, W1, W3, WRITE
from .lakehelp import build_rows

THURSDAY = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)  # W3's week, outside both windows


def make(tmp_path, lake_root, pg_url, now=THURSDAY, fake=None, control_plane=None):
    fake = fake or FakeJobs()
    st = Settings(origin=ORIGIN, session_secret=SECRET, enroll_token=TOKEN, lake_url=str(lake_root),
                  cache_dir=tmp_path / "cache", store=FileStore(tmp_path / "state"),
                  control=control_plane or ControlPlane(url_connect(pg_url)), jobs=fake,
                  snapshots=FileStore(tmp_path / "snapshots")).check()  # fmt: skip
    app = create_app(st, now=lambda: now)
    c = TestClient(app, base_url=ORIGIN)
    c.cookies.set("admin_session", app.state.auth.start_session("cred-abcdefgh"))
    return app, c, fake


def post(c, url, body):
    return c.post(url, json=body, headers=WRITE)


def chains_published(lake_root, week: str = W1, build: str = B1) -> None:
    """The served build's snapshot carries the seed's chain flags (control.chain_flags' first rows,
    dbt/seeds/chain_overrides.csv), as after the first Publish with chain flags: a test about something else then has
    no chain flag pending."""
    import csv
    from pathlib import Path

    with (Path(__file__).resolve().parents[1] / "dbt" / "seeds" / "chain_overrides.csv").open(
        newline=""
    ) as f:
        chains = [
            {"roaster_id": r["roaster_id"], "chain": r["is_chain"] == "true"} for r in csv.DictReader(f)
        ]
    doc = decisions.snapshot("s0", "2026-10-19T00:00:00Z", [], chains=chains)
    Lake(str(lake_root)).write("builds", f"builds/run_date={week}/build={build}-snapshot.parquet",
                               build_rows(build, week, {"kind": "snapshot", "unique_id": doc["snapshot_id"],
                                          "checksum": decisions.digest(doc), "payload": json.dumps(doc, sort_keys=True)}))  # fmt: skip


def audit(app):
    rows, _ = app.state.writes.control.audit_log(500)
    return rows


def _draft_build(lake_root, draft_id, snapshot_doc, passed=True, built=None):
    """What the build job records for a draft (cli._build): its builds rows with kind draft and snapshot, and its
    release_changes. Written here with a writable lake, as the job would."""
    lake = Lake(str(lake_root))
    b3 = "20261105T120000-cccccc"
    lake.write("builds", f"builds/run_date={W3}/build={b3}.parquet", build_rows(
        b3, W3,
        {"kind": "build", "unique_id": "build", "status": "pass" if passed else "fail"},
        {"kind": "draft", "unique_id": draft_id},
        {"kind": "snapshot", "unique_id": snapshot_doc["snapshot_id"], "checksum": decisions.digest(snapshot_doc),
         "payload": json.dumps(snapshot_doc, sort_keys=True)},
        built_at=built or datetime(2026, 11, 5, 12, 30, tzinfo=UTC),
    ))  # fmt: skip
    import pyarrow as pa

    from coffeedata.lake import SCHEMAS

    rows = [{"build_id": b3, "table_name": "public_coffee", "item": "c1", "change": "removed",
             "reason": "decision:exclude"}]  # fmt: skip
    lake.write_ops("release_changes", W3, b3, pa.Table.from_pylist(rows, SCHEMAS["release_changes"]))
    return b3
