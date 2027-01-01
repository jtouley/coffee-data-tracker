"""Shared admin test setup."""

import json
import os
from datetime import UTC, date, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from admin.config import Settings
from admin.main import create_app
from admin.store import FileStore
from coffeedata import control
from coffeedata.lake import SCHEMAS, Lake

from .lakehelp import build_rows

W1, W2, W3 = "2026-10-19", "2026-10-26", "2026-11-02"


B1, B2 = "20261020T030000-aaaaaa", "20261027T030000-bbbbbb"
ORIGIN = "http://localhost:8001"
SECRET = "s" * 40
TOKEN = "enroll-token-0123456789-0123456789-abcdef"


def ts(d: str, h: int = 9) -> datetime:
    return datetime.fromisoformat(d).replace(hour=h, tzinfo=UTC)


def _ops(lake: Lake, run_date: str, build: str, table: str, rows: list[dict]) -> None:
    lake.write_ops(
        table, run_date, build, pa.Table.from_pylist([{"build_id": build} | r for r in rows], SCHEMAS[table])
    )


def _release(lake: Lake, run_date: str, build: str, table: str, rows: list[dict]) -> None:
    path = lake.root / "releases" / f"run_date={run_date}" / f"build={build}" / f"{table}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)


def _fetch(rid, status, http=None, sg=None, cf=None, partial=False, at=None, run_date=W2):
    blocks = (
        [{"at": at or ts(run_date), "status": http, "host": rid, "sg_captcha": sg, "cf_mitigated": cf}]
        if http and http != 200
        else None
    )
    return {"run_date": date.fromisoformat(run_date), "batch_id": "b", "fetched_at": at or ts(run_date),
            "roaster_id": rid, "adapter": "shopify", "status": status, "error": None if status == "ok" else f"HTTP {http}",
            "products": 3, "http_statuses": [{"status": http, "responses": 2}] if http else [], "blocks": blocks,
            "partial": partial}  # fmt: skip


def build_lake(root) -> Lake:
    """Two weeks, two builds (the first passing and served, the second failing), ops tables for the second only, and
    a third week with fetches only."""
    lake = Lake(str(root))
    lake.write(
        "fetches", f"fetches/run_date={W1}/batch=a.parquet", [_fetch("good.example", "ok", 200, run_date=W1)]
    )
    lake.write("fetches", f"fetches/run_date={W2}/batch=a.parquet", [
        _fetch("good.example", "ok", 200),
        _fetch("sg.example", "error", 202, sg="1"),
        _fetch("sg.example", "error", 202, sg="1", at=ts(W2, 15)),
        _fetch("cf.example", "error", 403, cf="challenge"),
        _fetch("rl.example", "error", 429),
        _fetch("part.example", "ok", 200, partial=True),
        _fetch("q.example", "crashed"),
    ])  # fmt: skip
    lake.write(
        "fetches", f"fetches/run_date={W3}/batch=a.parquet", [_fetch("good.example", "ok", 200, run_date=W3)]
    )
    for week, conn, h, status in ((W2, "shopify", 9, "done"), (W2, "woocommerce", 9, "done"), (W2, "shopify", 15, "failed"),
                                  (W2, None, 20, "done")):  # fmt: skip
        control.write(lake, {"run_date": week, "job": "crawl" if conn else "merge", "connector": conn,
                             "attempt_id": f"a{h}{conn}", "started_at": ts(week, h), "ended_at": ts(week, h + 1),
                             "status": status, "todo": 10, "ok": 8, "errors": 2, "http_429": 1,
                             "detail": {"execution": f"exec-{h}"}})  # fmt: skip
    control.write(lake, {"run_date": W2, "job": "crawl", "connector": "generic", "attempt_id": "arm1",
                         "started_at": ts(W2, 10), "status": "done", "detail": {"arm": "b"}})  # fmt: skip
    builds = []
    for build, week, passed, built in ((B1, W1, True, ts(W1, 20)), (B2, W2, False, ts(W2, 20))):
        builds += build_rows(
            build, week,
            {"kind": "build", "unique_id": "build", "status": "pass" if passed else "fail"},
            {"kind": "node", "unique_id": "test.a", "resource_type": "test", "status": "pass"},
            {"kind": "node", "unique_id": "test.z_fails", "resource_type": "test",
             "status": "pass" if passed else "fail", "failures": 0 if passed else 3},
            {"kind": "node", "unique_id": "test.warns", "resource_type": "test", "status": "warn"},
            {"kind": "node", "unique_id": "model.x", "resource_type": "model", "status": "success"},
            {"kind": "metric", "unique_id": "listed_coffees", "value": 10.0 if passed else 12.0},
            {"kind": "metric", "unique_id": "only_" + build[-1], "value": 1.0},
            built_at=built, git_sha="abc123", ci_run_url="https://github.com/x/y/actions/runs/1",
        )  # fmt: skip
        lake.write("builds", f"builds/run_date={week}/build={build}.parquet", builds[-7:])
    lake.write("serving_log", "serving_log/serve_id=1.parquet", [{"served_at": ts(W1, 21), "action": "serve",
               "build_id": B1, "run_date": date.fromisoformat(W1), "reason": "weekly", "actor": "ci",
               "ci_run_url": "javascript:alert(1)"}])  # fmt: skip
    (lake.root / "marts").mkdir(exist_ok=True)
    pq.write_table(pa.Table.from_pylist([{"build_id": B1, "run_date": date.fromisoformat(W1), "served_at": ts(W1, 21),
                                          "reason": "weekly"}]), lake.root / "marts" / "release.parquet")  # fmt: skip
    dim = [{"coffee_id": "c1", "roaster_id": "good.example", "title": "Guji", "origin_country": "Ethiopia",
            "process": "natural", "in_stock": True, "min_price_usd": 18.0, "price_per_100g": 5.3, "is_listed": True,
            "url": "https://good.example/p/1"},
           {"coffee_id": "c2", "roaster_id": "good.example", "title": "Huila", "origin_country": "Colombia",
            "process": "washed", "in_stock": False, "min_price_usd": 22.0, "price_per_100g": 6.5, "is_listed": True,
            "url": "javascript:alert(1)"}]  # fmt: skip
    _release(lake, W1, B1, "dim_coffee", dim)
    _release(lake, W2, B2, "dim_coffee", dim)
    _ops(lake, W2, B2, "product_decisions", [
        {"coffee_id": "c1", "roaster_id": "good.example", "product_id": "1", "title": "Guji 100%_off", "is_listed": True,
         "is_coffee": True, "classified_by": "verdict", "reason": "verdict:coffee", "url": "https://good.example/p/1"},
        {"coffee_id": "c2", "roaster_id": "good.example", "product_id": "2", "title": "Huila", "is_listed": False,
         "is_coffee": True, "classified_by": "rules", "reason": "rules:coffee"},
        {"coffee_id": "m1", "roaster_id": "other.example", "product_id": "3", "title": "Mug", "is_listed": True,
         "is_coffee": False, "classified_by": "rules", "reason": "excluded:merch"},
    ])  # fmt: skip
    _ops(lake, W2, B2, "release_changes", [
        {"table_name": "public_coffee", "item": "c2", "change": "changed", "reason": "delisted"},
        {"table_name": "public_coffee", "item": "c9", "change": "removed", "reason": "unexplained"},
        {"table_name": "public_price_event", "item": "e1", "change": "added", "reason": "new_run"},
    ])  # fmt: skip
    _ops(lake, W2, B2, "run_completeness", [
        {"run_date": date.fromisoformat(W2), "roaster_id": r, "attempted": a, "ok": ok, "quarantined": q,
         "partial": p, "challenge": c, "unavailable": False}
        for r, a, ok, q, p, c in (("good.example", True, True, False, False, None),
                                  ("sg.example", True, False, False, False, "siteground"),
                                  ("cf.example", True, False, False, False, "cloudflare"),
                                  ("rl.example", True, False, False, False, None),
                                  ("part.example", True, True, False, True, None),
                                  ("q.example", False, False, True, False, None),
                                  ("never.example", False, False, False, False, None))
    ])  # fmt: skip
    return Lake(str(root), read_only=True)


def tree(root) -> list:
    return sorted(
        (p.relative_to(root).as_posix(), p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*")
    )


def _app(tmp_path, lake_dir, **kw):
    st = Settings(origin=ORIGIN, session_secret=kw.pop("secret", SECRET), enroll_token=TOKEN, lake_url=str(lake_dir),
                  cache_dir=tmp_path / "cache", store=FileStore(tmp_path / "state")).check()  # fmt: skip
    return create_app(st, **kw)


WRITE = {"X-Requested-With": "fetch", "Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
_TF = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "terraform")


def _tf_create(address: str, rtype: str, after: dict, unknown: dict | None = None) -> dict:
    return {
        "address": address,
        "type": rtype,
        "name": address.split(".")[1].split("[")[0],
        "mode": "managed",
        "change": {"actions": ["create"], "before": None, "after": after, "after_unknown": unknown or {}},
    }


_ADMIN_SECRETS = ("ADMIN_ENROLL_TOKEN", "ADMIN_HF_TOKEN", "ADMIN_SESSION_SECRET")
_ADMIN_LOG = 'resource.type="cloud_run_revision" AND resource.labels.service_name="registry-coffee-admin"'
ADMIN_PLAN_OFF = [
    _tf_create("google_project_service.admin_storage", "google_project_service",
               {"service": "storage.googleapis.com", "disable_on_destroy": False}),
    _tf_create("google_service_account.admin", "google_service_account",
               {"account_id": "registry-coffee-admin-run", "display_name": "admin.registry.coffee (runtime)"},
               {"email": True, "member": True, "name": True}),
    *[_tf_create(f'google_secret_manager_secret.admin["{s}"]', "google_secret_manager_secret",
                 {"secret_id": s, "replication": [{"auto": [{}]}]}, {"id": True, "name": True})
      for s in _ADMIN_SECRETS],
    *[_tf_create(f'google_secret_manager_secret_iam_member.admin["{s}"]', "google_secret_manager_secret_iam_member",
                 {"role": "roles/secretmanager.secretAccessor"}, {"member": True, "secret_id": True})
      for s in _ADMIN_SECRETS],
    # admin-secrets.yml's account (made by genesis, named by its fixed email): add versions and read metadata. Once
    # the control plane is on.
    *[_tf_create(f'google_secret_manager_secret_iam_member.admin_secrets_writer["{s}-{k}"]',
                 "google_secret_manager_secret_iam_member",
                 {"role": r, "member": "serviceAccount:registry-coffee-admin-secrets@coffee-data-tracker.iam.gserviceaccount.com"},
                 {"secret_id": True})
      for s in _ADMIN_SECRETS
      for k, r in (("add_version", "roles/secretmanager.secretVersionAdder"), ("metadata", "roles/secretmanager.viewer"))],
]  # fmt: skip
ADMIN_PLAN_SWITCH = [
    _tf_create("google_cloud_run_v2_service.admin[0]", "google_cloud_run_v2_service",
               {"name": "registry-coffee-admin", "location": "us-central1", "ingress": "INGRESS_TRAFFIC_ALL",
                "template": [{"scaling": [{"min_instance_count": 0, "max_instance_count": 1}],
                              "containers": [{"image": "us-docker.pkg.dev/cloudrun/container/hello",
                                              "command": None, "args": None}]}]},
               {"template": [{"service_account": True}], "uri": True}),
    _tf_create("google_cloud_run_v2_service_iam_member.admin_public[0]", "google_cloud_run_v2_service_iam_member",
               {"name": "registry-coffee-admin", "location": "us-central1", "role": "roles/run.invoker",
                "member": "allUsers"}),
    _tf_create("google_cloud_run_v2_service_iam_member.admin_deploy[0]", "google_cloud_run_v2_service_iam_member",
               {"name": "registry-coffee-admin", "location": "us-central1", "role": "roles/run.developer",
                "member": "serviceAccount:registry-coffee-deploy@coffee-data-tracker.iam.gserviceaccount.com"}),
    _tf_create("google_cloud_run_domain_mapping.admin[0]", "google_cloud_run_domain_mapping",
               {"name": "admin.registry.coffee", "location": "us-central1",
                "spec": [{"route_name": "registry-coffee-admin"}]}, {"status": True}),
    _tf_create("google_monitoring_alert_policy.admin_errors[0]", "google_monitoring_alert_policy",
               {"display_name": "admin.registry.coffee: errors", "combiner": "OR",
                "conditions": [{"condition_matched_log": [
                    {"filter": _ADMIN_LOG + " AND (severity>=ERROR OR httpRequest.status>=500)"}]}]},
               {"notification_channels": True, "name": True}),
    _tf_create("google_monitoring_alert_policy.admin_passkeys[0]", "google_monitoring_alert_policy",
               {"display_name": "admin.registry.coffee: passkeys changed", "combiner": "OR",
                "conditions": [{"condition_matched_log": [
                    {"filter": _ADMIN_LOG + ' AND jsonPayload.event="admin_auth"'}]}]},
               {"notification_channels": True, "name": True}),
    _tf_create("google_monitoring_alert_policy.admin_cold_start[0]", "google_monitoring_alert_policy",
               {"display_name": "admin.registry.coffee: cold start p95 > 2 s", "combiner": "OR"},
               {"notification_channels": True, "name": True}),
]  # fmt: skip


def plan_guard_results(changes: list[dict], configuration: dict | None = None) -> dict[str, list[str]]:
    """Each guard's failing addresses for the guard's own good plan plus these changes."""
    import importlib.util
    import sys

    root = os.path.dirname(os.path.dirname(_TF))
    path = os.path.join(root, "scripts", "tf_plan_guard.py")
    spec = importlib.util.spec_from_file_location("tf_plan_guard_for_admin", path)
    guard = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = guard
    spec.loader.exec_module(guard)
    with open(os.path.join(root, "tests", "fixtures", "tf_plan", "good.json")) as f:
        doc = json.load(f)
    doc["resource_changes"] += changes
    if configuration is not None:
        doc["configuration"] = configuration
    return {name: bad for name, _, bad in guard.run_guards(guard.load(json.dumps(doc)))}


@pytest.fixture
def admin_lake(tmp_path):
    return build_lake(tmp_path / "lake")
