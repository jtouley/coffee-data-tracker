"""Every admin page's data: plain queries over named lake files, through a read-only Lake. Nothing here writes,
summarises with a model or guesses: each function returns rows and counts, and the name of the file they came from.

Each function takes the lake and a DuckDB connection (`Lake.connect()`), so the caller can run it with a timeout and
interrupt it. Missing files are not errors: a table with no files yet reads as no rows.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from coffeedata import control, quality
from coffeedata.connectors import CONNECTORS
from coffeedata.lake import Lake, no_files
from coffeedata.registry import load_seed

from .health import verdict

# A build passed when its gate row says so and no node failed: quality.builds' rule (and dbt stg_builds'), checked
# against it in tests/test_admin.py, written here once so the admin reads it through the request's connection.
PASSED = (
    "bool_or(kind = 'build' and status = 'pass') and not bool_or(coalesce(status, '') in ('error', 'fail'))"
)

STAGES = ("merge", "enrich", "classify", "build")
LANDED = ("done", "deadline")
HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
HTTPS = re.compile(r"^https://[^\s\"'<>\\]+$")


def store_url(roaster_id: str | None) -> str | None:
    """A roaster's store, when its id is a hostname (they are: the store's domain)."""
    return f"https://{roaster_id}/" if roaster_id and HOST.match(roaster_id) else None


def safe_url(url: str | None) -> str | None:
    """Only https links are rendered; anything else (javascript:, data:, http) is shown as text, never linked."""
    return url if url and HTTPS.match(url) else None


def release_folder(lake: Lake, run_date: str, build_id: str) -> dict:
    """Where a build's release lives: a link to the dataset's folder on a remote lake, the path on a local one."""
    rel = f"releases/run_date={run_date}/build={build_id}"
    if lake.remote:
        repo, _, rev = lake.url.removeprefix("hf://datasets/").partition("@")
        return {"path": rel, "url": f"https://huggingface.co/datasets/{repo}/tree/{rev or 'main'}/{rel}"}
    return {"path": rel, "url": None}


def ops_src(lake: Lake, build_id: str, table: str) -> str | None:
    """A SQL read of one of a build's ops tables (quality.OPS_TABLES), or None when the build has none."""
    path = quality.ops_files(lake, build_id).get(table)
    return (
        f"read_parquet('{path.replace(chr(39), chr(39) * 2)}', hive_partitioning = false)" if path else None
    )


def _rows(cur) -> list[dict]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def _empty_ok(fn, default):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - duckdb.IOException; a table with no files yet
        if no_files(e) or "HTTP 404" in str(e):
            return default
        raise


def _iso(d: Any) -> str | None:
    return None if d is None else str(d)[:10]


# --- weeks and builds ---------------------------------------------------------------------------------------

WEEK = re.compile(r"run_date=(\d{4}-\d{2}-\d{2})")


def weeks(lake: Lake, con) -> list[str]:
    """Every week with fetches, job rows or builds, newest first, from the files' names alone (no file is read)."""
    found: set[str] = set()
    for table in ("fetches", "job_manifests", "builds"):
        for f in _empty_ok(lambda t=table: lake.names(t, con), []):
            m = WEEK.search(f)
            if m and m.group(1) != "0000-00-00":
                found.add(m.group(1))
    return sorted(found, reverse=True)


def builds(lake: Lake, con, run_date: str | None = None, drafts: bool = False) -> list[dict]:
    """Every build (or a week's), newest first: id, week, when, verdict, commit and CI run. A draft build never served
    is left out unless `drafts` (Release lists them): it isn't the week's build or a passing baseline, the rule of
    stg_builds and quality.unpublished_drafts."""
    where = "and run_date = ?" if run_date else ""
    scan = lake.scan_week("builds", run_date) if run_date else lake.scan("builds")
    if not drafts:
        where += f""" and build_id not in (
            select build_id from {scan} where kind = 'draft' and build_id is not null
            except select build_id from {lake.scan("serving_log")} where build_id is not null)"""
    sql = f"""
        select build_id, any_value(run_date)::varchar as run_date, max(built_at) as built_at,
               {PASSED} as passed, coalesce(bool_or(kind = 'held'), false) as held,
               any_value(git_sha) as git_sha, any_value(ci_run_url) as ci_run_url,
               any_value(dbt_version) as dbt_version, max(duration_s) as duration_s
        from {scan} where build_id is not null {where}
        group by build_id order by max(built_at) desc, build_id desc"""
    rows = _empty_ok(lambda: _rows(con.execute(sql, [date.fromisoformat(run_date)] if run_date else [])), [])
    for r in rows:
        r["ci_run_url"] = safe_url(r["ci_run_url"])
    return rows


def served(lake: Lake, con) -> dict | None:
    """The release customers get now (marts/release.parquet), with its serving_log row: who served it, why, and
    the CI run that did."""
    src = ", ".join("'" + s.replace("'", "''") + "'" for s in lake.mart_sources("release"))
    try:  # quality.served's read, through this connection; only a missing file means nothing is served
        rows = _rows(con.execute(f"select * from read_parquet([{src}])"))
    except Exception as e:  # noqa: BLE001 - duckdb.IOException / HTTPException
        if no_files(e) or "HTTP 404" in str(e):
            return None
        raise
    cur = rows[0] if rows else None
    if not cur:
        return None
    out: dict[str, Any] = {k: (str(v) if v is not None else None) for k, v in cur.items()}
    log = _empty_ok(
        lambda: _rows(
            con.execute(
                f"select served_at, action, reason, actor, ci_run_url, previous_build_id "
                f"from {lake.scan('serving_log')} where build_id = ? order by served_at desc limit 1",
                [cur["build_id"]],
            )
        ),
        [],
    )
    out["log"] = log[0] if log else None
    if out["log"]:
        out["log"]["ci_run_url"] = safe_url(out["log"]["ci_run_url"])
    out["folder"] = release_folder(lake, _iso(cur["run_date"]) or "", cur["build_id"])
    return out


def week_build(lake: Lake, con, week: str) -> dict | None:
    """The week's latest build: the one whose ops tables describe the week."""
    rows = builds(lake, con, week)
    return rows[0] if rows else None


# --- Week ---------------------------------------------------------------------------------------------------


def job_rows(lake: Lake, con, run_date: str) -> list[dict]:
    """control.rows through this connection: the latest row per attempt (only a 'running' row: it died)."""
    q = f"""select * from {lake.scan_week("job_manifests", run_date)} where run_date = ?
            qualify row_number() over (partition by attempt_id order by (status <> 'running') desc,
                                       ended_at desc nulls last) = 1"""
    return [r for r in _rows(con.execute(q, [date.fromisoformat(run_date)])) if r["attempt_id"]]


def week(lake: Lake, con, run_date: str) -> dict:
    """Did the week land: every job attempt (job_manifests, the latest row per attempt), each connector's passes in
    order, the stages after the crawl, and the served release."""
    attempts = _empty_ok(lambda: job_rows(lake, con, run_date), [])
    # One order however DuckDB reads the files: jobs that start in the same second sort by job, connector, attempt.
    attempts.sort(key=lambda r: (r["started_at"], r["job"] or "", r["connector"] or "", r["attempt_id"]))
    by_connector: dict[str, int] = {}
    rows = []
    for r in attempts:
        d = control.detail_of(r)
        arm = control.is_arm(r)
        if r["job"] in ("crawl", "crawl-retry") and not arm:
            by_connector[r["connector"]] = by_connector.get(r["connector"], 0) + 1
            pass_no: int | None = by_connector[r["connector"]]
        else:
            pass_no = None
        rows.append(
            {
                "attempt_id": r["attempt_id"],
                "job": r["job"],
                "connector": r["connector"],
                "pass": pass_no,
                "arm": arm,
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "status": r["status"],
                "todo": r["todo"],
                "ok": r["ok"],
                "errors": r["errors"],
                "parked": r["parked"],
                "skipped": r["skipped"],
                "http_429": r["http_429"],
                "http_430": r["http_430"],
                "egress_ips": list(r["egress_ips"] or []),
                "refusals": [dict(x) for x in r.get("refusals") or []],
                "detail": d,
                "execution": d.get("execution"),
                "build_id": d.get("build_id"),
                "code_version": r["code_version"],
            }
        )
    crawls = [r for r in rows if r["job"] in ("crawl", "crawl-retry") and not r["arm"]]
    connectors = []
    for name in CONNECTORS:
        mine = [r for r in crawls if r["connector"] == name]
        connectors.append(
            {
                "connector": name,
                "landed": any(r["status"] in LANDED for r in mine),
                "passes": len(mine),
                "latest": mine[-1]["status"] if mine else "missing",
            }
        )
    stages = {}
    for job in STAGES:
        mine = [r for r in rows if r["job"] == job]
        stages[job] = mine[-1]["status"] if mine else "missing"
    built = builds(lake, con, run_date)
    if built:  # the build's verdict, not just whether its job ended
        # when each was first served (serving_log): a week's release stays published once a later week replaces it
        ids = [b["build_id"] for b in built]
        first = dict(
            _empty_ok(
                lambda: con.execute(
                    f"""select build_id, min(served_at) from {lake.scan("serving_log")}
                        where build_id in (select unnest(?)) group by 1""",
                    [ids],
                ).fetchall(),
                [],
            )
        )
        for b in built:
            b["served_at"] = first.get(b["build_id"])
        stages["build"] = verdict(built[0])
    return {
        "week": run_date,
        "rows": rows,
        "connectors": connectors,
        "landed": sum(c["landed"] for c in connectors),
        "stages": stages,
        "builds": built,
        "source": ["job_manifests", "builds"],
    }


# --- Failures -----------------------------------------------------------------------------------------------


def _fields(con, scan: str, column: str) -> str:
    """The type of a nested column as DuckDB reads it (older files lack fields added later)."""
    rows = con.execute(f"select column_name, column_type from (describe select * from {scan})").fetchall()
    return next((typ for name, typ in rows if name == column), "")  # files from before the column: none


def _challenge_sql(con, scan: str) -> str:
    """dbt stg_fetches' challenge rule, on the fields this lake's fetches have."""
    t = _fields(con, scan, "blocks")
    arms = []
    if "sg_captcha" in t:
        arms.append(
            "when list_bool_or(list_transform(blocks, lambda b: b.sg_captcha is not null)) then 'siteground'"
        )
    if "cf_mitigated" in t:
        arms.append(
            "when list_bool_or(list_transform(blocks, lambda b: lower(b.cf_mitigated) = 'challenge')) then 'cloudflare'"
        )
    if not arms:
        return "null"
    return f"case when status = 'error' then case {' '.join(arms)} end end"


def failures(lake: Lake, con, run_date: str) -> dict:
    """Which stores failed this week and why: fetch counts by status and by HTTP status (fetches), challenge,
    partial and quarantined from the week's build's run_completeness when it has one (else from fetches, by the same
    rule), and every failed store with its evidence."""
    scan = lake.scan_week("fetches", run_date)
    d = date.fromisoformat(run_date)
    status = _empty_ok(
        lambda: dict(
            con.execute(
                f"select status, count(*) from {scan} where run_date = ? and roaster_id is not null group by 1",
                [d],
            ).fetchall()
        ),
        {},
    )
    http = _empty_ok(
        lambda: _rows(
            con.execute(
                f"""select h.status as http_status, count(distinct roaster_id) as stores, sum(h.responses) as responses
                    from {scan}, unnest(http_statuses) as t(h)
                    where run_date = ? and roaster_id is not null and h.status <> 200
                    group by 1 order by stores desc, http_status""",
                [d],
            )
        ),
        [],
    )
    build = week_build(lake, con, run_date)
    ops = quality.ops_files(lake, build["build_id"]) if build else {}
    challenge = _challenge_sql(con, scan) if status else "null"
    # Each roaster's week: its latest attempt, and every HTTP status it saw across attempts.
    stores = _empty_ok(
        lambda: _rows(
            con.execute(
                f"""with f as (select *, {challenge} as challenge from {scan}
                               where run_date = ? and roaster_id is not null),
                    h as (select roaster_id, list(distinct x.status order by x.status) as http_statuses
                          from f, unnest(f.http_statuses) as t(x) where x.status <> 200 group by roaster_id),
                    a as (select roaster_id, count(*) as attempts,
                                 arg_max(status, fetched_at) as status, arg_max(error, fetched_at) as error,
                                 arg_max(adapter, fetched_at) as adapter, max(fetched_at) as last_at,
                                 bool_or(status = 'ok') as any_ok, bool_or(coalesce(partial, false)) as partial,
                                 arg_max(challenge, fetched_at) filter (where challenge is not null) as challenge
                          from f group by roaster_id)
                    select a.*, coalesce(h.http_statuses, []) as http_statuses
                    from a left join h using (roaster_id)""",
                [d],
            )
        ),
        [],
    )
    completeness = None
    if "run_completeness" in ops:
        src = ops["run_completeness"].replace("'", "''")
        completeness = _rows(
            con.execute(
                f"""select roaster_id, attempted, ok, unavailable, quarantined, partial, partial_reason, challenge,
                           adapter, expected_from
                    from read_parquet('{src}', hive_partitioning = false)"""
            )
        )
    if completeness is not None:
        source = "run_completeness"
        counts = {
            "expected": len(completeness),
            "not_attempted": sum(not r["attempted"] for r in completeness),
            "failed": sum(bool(r["attempted"] and not r["ok"]) for r in completeness),
            "siteground": sum(r["challenge"] == "siteground" for r in completeness),
            "cloudflare": sum(r["challenge"] == "cloudflare" for r in completeness),
            "partial": sum(bool(r["partial"]) for r in completeness),
            "quarantined": sum(bool(r["quarantined"]) for r in completeness),
            "unavailable": sum(bool(r["unavailable"]) for r in completeness),
        }
        flags = {r["roaster_id"]: r for r in completeness}
    else:
        source = "fetches"
        counts = {
            "expected": None,
            "not_attempted": None,
            "failed": sum(not r["any_ok"] and r["status"] == "error" for r in stores),
            "siteground": sum(not r["any_ok"] and r["challenge"] == "siteground" for r in stores),
            "cloudflare": sum(not r["any_ok"] and r["challenge"] == "cloudflare" for r in stores),
            "partial": sum(bool(r["any_ok"] and r["partial"]) for r in stores),
            "quarantined": sum(r["status"] == "crashed" for r in stores),
            "unavailable": sum(r["status"] == "unavailable" for r in stores),
        }
        flags = {}
    failed = []
    for r in stores:
        f = flags.get(r["roaster_id"]) or {}
        bad = (
            (not r["any_ok"])
            or r["partial"]
            or f.get("partial")
            or f.get("quarantined")
            or (f and not f.get("ok"))
        )
        if not bad:
            continue
        failed.append(
            r
            | {
                "challenge": f.get("challenge", r["challenge"]),
                "quarantined": bool(f.get("quarantined")) or r["status"] == "crashed",
                "partial": bool(f.get("partial") or r["partial"]),
                "partial_reason": f.get("partial_reason"),
                "url": store_url(r["roaster_id"]),
                "error": (r["error"] or "")[:300] or None,
            }
        )
    failed.sort(key=lambda r: (r["any_ok"], r["challenge"] or "~", r["roaster_id"]))
    return {
        "week": run_date,
        "fetches": sum(status.values()),
        "by_status": status,
        "http": http,
        "counts": counts,
        "counts_source": source,
        "build_id": build["build_id"] if build else None,
        "stores": failed,
        "source": ["fetches", *(["run_completeness"] if source == "run_completeness" else [])],
    }


def failing_streaks(lake: Lake, con, run_date: str, weeks: int = 8) -> list[dict]:
    """Stores that keep failing: each store without a complete ok fetch this week (no ok fetch, or only a partial
    one: the Failures list's rule on `fetches`, bool_or(partial)), with how many weeks in a row, back from this one, it has been so
    (of the last `weeks` weeks with fetches). Two or more, longest first."""
    scan = lake.scan("fetches")
    rows = _empty_ok(
        lambda: _rows(
            con.execute(
                f"""with w as (select distinct run_date from {scan} where run_date <= ? order by run_date desc
                               limit {int(weeks)}),
                    s as (select run_date, roaster_id,
                                 not bool_or(status = 'ok') or bool_or(coalesce(partial, false)) as bad,
                                 arg_max(status, fetched_at) as status, arg_max(error, fetched_at) as error,
                                 arg_max(adapter, fetched_at) as adapter, bool_or(status = 'ok') as any_ok
                          from {scan} where roaster_id is not null and run_date in (select run_date from w)
                          group by all)
                    select run_date::varchar as week, roaster_id, bad, status, error, adapter, any_ok
                    from s order by roaster_id, run_date desc""",
                [date.fromisoformat(run_date)],
            )
        ),
        [],
    )
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["roaster_id"], []).append(r)
    all_weeks = sorted({r["week"] for r in rows}, reverse=True)
    out = []
    for rid, mine in by.items():
        seen = {r["week"]: r for r in mine}
        if run_date not in seen or not seen[run_date]["bad"]:
            continue
        streak = 0
        for w in all_weeks:  # a week it wasn't fetched, or fetched ok, ends the run
            if w in seen and seen[w]["bad"]:
                streak += 1
            else:
                break
        if streak >= 2:
            cur = seen[run_date]
            out.append({"roaster_id": rid, "weeks": streak, "capped": streak == len(all_weeks) == weeks,
                        "adapter": cur["adapter"],
                        "status": "partial" if cur["any_ok"] else cur["status"],
                        "error": (cur["error"] or "")[:300] or None, "url": store_url(rid)})  # fmt: skip
    out.sort(key=lambda r: (-r["weeks"], r["roaster_id"]))
    return out


def failure_trend(lake: Lake, con, limit: int = 12) -> list[dict]:
    """Per week, newest first: fetch attempts, stores that never fetched ok, and stores that saw a 202 or a 429."""
    scan = lake.scan("fetches")
    return _empty_ok(
        lambda: _rows(
            con.execute(
                f"""with s as (
                        select run_date, roaster_id, bool_or(status = 'ok') as ok, count(*) as attempts,
                               bool_or(list_bool_or(list_transform(http_statuses, lambda h: h.status = 202))) as s202,
                               bool_or(list_bool_or(list_transform(http_statuses, lambda h: h.status = 429))) as s429
                        from {scan} where roaster_id is not null group by all)
                    select run_date::varchar as week, sum(attempts) as fetches, count(*) as stores,
                           count(*) filter (where not ok) as failed,
                           count(*) filter (where coalesce(s202, false)) as stores_202,
                           count(*) filter (where coalesce(s429, false)) as stores_429
                    from s group by run_date order by run_date desc limit {int(limit)}"""
            )
        ),
        [],
    )


# --- Gate ---------------------------------------------------------------------------------------------------


def previous_passing(all_builds: list[dict], build_id: str) -> str | None:
    """The last passing build before this one (all_builds: builds(), newest first)."""
    ids = [b["build_id"] for b in all_builds]
    if build_id not in ids:
        return None
    return next((b["build_id"] for b in all_builds[ids.index(build_id) + 1 :] if b["passed"]), None)


def gate(lake: Lake, con, build_id: str) -> dict:
    """The build's DQ tests (builds kind=node, resource_type test) with status and failures, failing first, and its
    metrics (kind=metric) against the previous passing build."""
    scan = lake.scan("builds")
    tests = _rows(
        con.execute(
            f"""select unique_id, status, failures, execution_s from {scan}
                where build_id = ? and kind = 'node' and resource_type in ('test', 'unit_test')
                order by case status when 'error' then 0 when 'fail' then 1 when 'warn' then 2 else 3 end,
                         unique_id""",
            [build_id],
        )
    )
    other = _rows(
        con.execute(
            f"""select resource_type, status, count(*) as n from {scan}
                where build_id = ? and kind = 'node' group by all order by all""",
            [build_id],
        )
    )
    all_builds = builds(lake, con)  # never an unpublished draft: one isn't anyone's baseline
    if build_id not in {
        b["build_id"] for b in all_builds
    }:  # this build is a draft: place it among them by time
        own = [b for b in builds(lake, con, drafts=True) if b["build_id"] == build_id]
        all_builds = sorted(all_builds + own, key=lambda b: (b["built_at"], b["build_id"]), reverse=True)
    prev = previous_passing(all_builds, build_id)
    metrics = _rows(
        con.execute(
            f"""with m as (select build_id, unique_id, value from {scan} where kind = 'metric' and build_id in (?, ?))
                select coalesce(a.unique_id, b.unique_id) as metric, a.value as value, b.value as previous
                from (select * from m where build_id = ?) a
                full join (select * from m where build_id = ?) b using (unique_id)
                order by metric""",
            [build_id, prev or "", build_id, prev or ""],
        )
    )
    for m in metrics:
        a, b = m["value"], m["previous"]
        m["change"] = None if a is None or b is None else a - b
        m["ratio"] = None if a is None or not b else a / b
    info = [b for b in all_builds if b["build_id"] == build_id]
    by_status: dict[str, int] = {}
    for t in tests:
        by_status[t["status"] or "none"] = by_status.get(t["status"] or "none", 0) + 1
    return {
        "build": info[0] if info else None,
        "previous": prev,
        "tests": tests,
        "by_status": by_status,
        "nodes": other,
        "metrics": metrics,
        "source": ["builds"],
    }


# --- Changes ------------------------------------------------------------------------------------------------


def changes(
    lake: Lake,
    con,
    build_id: str,
    table: str | None = None,
    change: str | None = None,
    reason: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict:
    """The build's release_changes (ops): counts by table, change and reason, and the rows, filtered."""
    src = ops_src(lake, build_id, "release_changes")
    if src is None:
        return {"recorded": False, "build_id": build_id, "source": ["release_changes"]}
    counts = _rows(
        con.execute(
            f"select table_name, change, reason, count(*) as n from {src} group by all order by table_name, change, n desc, reason"
        )
    )
    where, params = [], []
    for col, val in (("table_name", table), ("change", change), ("reason", reason)):
        if val:
            where.append(f"{col} = ?")
            params.append(val)
    w = f"where {' and '.join(where)}" if where else ""
    total = con.execute(f"select count(*) from {src} {w}", params).fetchone()[0]
    rows = _rows(
        con.execute(
            f"select table_name, item, change, reason from {src} {w} "
            f"order by reason = 'unexplained' desc, table_name, change, reason, item limit ? offset ?",
            [*params, int(limit), int(offset)],
        )
    )
    return {
        "recorded": True,
        "build_id": build_id,
        "counts": counts,
        "unexplained": sum(c["n"] for c in counts if c["reason"] == "unexplained"),
        "total": sum(c["n"] for c in counts),
        "matching": total,
        "rows": rows,
        "source": ["release_changes"],
    }


# --- Queue and Case: the build's flags (ops mart_flags) --------------------------------------------------------

QUEUE_STATES = ("open", "ready", "doubted")
QUEUE_PAGE = 100


def _subjects(src: str, where: str) -> str:
    """The build's flags summed up per product (one row each), filtered by `where`."""
    return f"""
        with f as (select * from {src}),
        s as (
            select coffee_id, any_value(roaster_id) as roaster_id, any_value(title) as title,
                   any_value(input_hash) as input_hash, any_value(evidence_hash) as evidence_hash,
                   any_value(decision) as decision, bool_or(ready_flags) as ready,
                   bool_or(coverage_problem) as coverage, any_value(public_rows) as public_rows,
                   count(*) filter (where polarity = 'supports') as supports,
                   count(*) filter (where polarity = 'doubts') as doubts,
                   count(*) filter (where polarity = 'restore') as restores,
                   list(distinct rule order by rule) as rules
            from f group by coffee_id
        )
        select * from s where {where}"""


def queue(lake: Lake, con, build_id: str, roaster: str | None = None, rule: str | None = None,
          state: str | None = None, offset: int = 0) -> dict:  # fmt: skip
    """The build's open flags by product (no decision applied in the build), sorted by the public rows a removal
    would touch, products with the same evidence together: one row per product, with its flags summed up, and the
    totals over every matching product. state: open (every product), ready (its removal is ready as far as the
    build can tell), doubted (a doubt is open)."""
    src = ops_src(lake, build_id, "mart_flags")
    if src is None:
        return {"recorded": False, "build_id": build_id}
    where, params = ["decision is null"], []
    if roaster:
        where.append("roaster_id = ?")
        params.append(roaster)
    if rule:
        where.append("coffee_id in (select coffee_id from f where rule = ?)")
        params.append(rule)
    where.append({"ready": "ready", "doubted": "doubts > 0"}.get(state or "", "true"))
    rows = _rows(con.execute(
        f"""with m as ({_subjects(src, " and ".join(where))}),
            g as (select *, count(*) over (partition by evidence_hash) as group_n,
                         sum(public_rows) over (partition by evidence_hash) as group_rows,
                         count(*) over () as matching_n, count(*) filter (where ready) over () as ready_n,
                         sum(public_rows) over () as rows_n from m)
            select * from g order by group_rows desc, evidence_hash, public_rows desc, coffee_id limit ? offset ?""",
        [*params, QUEUE_PAGE, int(offset)]))  # fmt: skip
    by_rule = con.execute(
        f"select rule, polarity, count(distinct coffee_id) from {src} where decision is null group by all order by all"
    ).fetchall()
    first = rows[0] if rows else {}
    return {"recorded": True, "build_id": build_id, "rows": rows, "matching": first.get("matching_n", 0),
            "ready": first.get("ready_n", 0), "public_rows": first.get("rows_n", 0), "by_rule": by_rule,
            "offset": int(offset), "page": QUEUE_PAGE}  # fmt: skip


def case(lake: Lake, con, build_id: str, coffee_id: str, weeks: int = 8) -> dict | None:
    """One product's flags and evidence (mart_flags), and its store's fetches over the last `weeks` runs."""
    src = ops_src(lake, build_id, "mart_flags")
    if src is None:
        return None
    flags = _rows(
        con.execute(f"select * from {src} where coffee_id = ? order by polarity, rule", [coffee_id])
    )
    if not flags:
        return None
    for f in flags:
        f["evidence"] = json.loads(f["evidence"]) if f["evidence"] else {}
    roaster = flags[0]["roaster_id"]
    fetches = _empty_ok(lambda: _rows(con.execute(
        f"""select run_date, count(*) as attempts, bool_or(status = 'ok') as ok,
                   max(products) filter (where status = 'ok') as products,
                   arg_max(status, fetched_at) as last_status, arg_max(error, fetched_at) as last_error,
                   arg_max(adapter, fetched_at) as adapter
            from {lake.scan("fetches")} where roaster_id = ? group by run_date order by run_date desc limit ?""",
        [roaster, weeks])), [])  # fmt: skip
    adapter = next((r["adapter"] for r in fetches if r["adapter"]), None)
    (summary,) = _rows(con.execute(_subjects(src, "coffee_id = ?"), [coffee_id]))  # the Queue's row for it
    return {"flags": flags, "product": flags[0], "summary": summary, "fetches": fetches, "adapter": adapter}


# --- Release and the guards: what the writes check against the lake ---------------------------------------------


def week_state(lake: Lake, con, week: str) -> dict:
    """For the job guards: has the week's merge a done row (job_manifests)."""
    rows = _empty_ok(lambda: job_rows(lake, con, week), [])
    return {
        "week": week,
        "merge_done": any(r["job"] == "merge" and r["status"] == "done" for r in rows),
    }


def releases(lake: Lake, con) -> dict:
    """Every build with its verdict, which are drafts and which were ever served: quality's one rule for each
    (quality.drafts, quality.ever_served). "Published" is derived from serving_log, never a status anyone sets."""
    all_builds = builds(lake, con, drafts=True)
    drafts = _empty_ok(lambda: quality.drafts(lake), {})
    ever = _empty_ok(lambda: quality.ever_served(lake), set())
    for b in all_builds:
        b["draft_id"] = drafts.get(b["build_id"])
        b["ever_served"] = b["build_id"] in ever
    return {"builds": all_builds, "by_draft": {d: b for b, d in drafts.items()}, "ever_served": ever}


def build_snapshot(lake: Lake, con, build_id: str) -> dict | None:
    """The decisions snapshot a build applied (quality.build_snapshot)."""
    return _empty_ok(lambda: quality.build_snapshot(lake, build_id), None)


def test_results(lake: Lake, con, test_ids: list[str]) -> dict[str, list[dict]]:
    """What each test crawl found (its job_manifests end row, detail.test = the id): the store answered when ok > 0."""
    if not test_ids:
        return {}
    rows = _empty_ok(lambda: _rows(con.execute(
        f"""select json_extract_string(detail, '$.test') as test_id, job, connector, status, ok, errors
            from {lake.scan("job_manifests")} where status <> 'running'
              and json_extract_string(detail, '$.test') in (select unnest(?::varchar[]))
            qualify row_number() over (partition by attempt_id order by ended_at desc nulls last) = 1""",
        [test_ids])), [])  # fmt: skip
    out: dict[str, list[dict]] = {}
    for r in rows:  # a full test crawl's five connectors share one test id
        out.setdefault(r["test_id"], []).append(r)
    return out


def leaving(lake: Lake, con, build_id: str, coffees: list[str] | None = None) -> dict:
    """How many public rows a build removes against the release it was compared with (release_changes): Publish
    asks the owner to type the count when it is over 50. `changed`: how many of `coffees` (a draft's decisions'
    coffees) change in public_coffee, whatever the reason (an undone include reads as reclassified)."""
    src = ops_src(lake, build_id, "release_changes")
    if src is None:
        return {"recorded": False, "removed": None, "changed": None}
    removed = con.execute(f"select count(*) from {src} where change = 'removed'").fetchone()[0]
    changed = con.execute(
        f"select count(distinct item) from {src} where table_name = 'public_coffee' "
        "and item in (select unnest(?::varchar[]))",
        [coffees or []],
    ).fetchone()[0]
    return {"recorded": True, "removed": removed, "changed": changed}


def roasters_moved(lake: Lake, con, build_id: str, roasters: list[str]) -> int | None:
    """How many public coffees of `roasters` (a draft's changed chain flags) a build adds or removes against the
    release it was compared with (release_changes; a coffee_id is `<roaster>:<product>`). None: not recorded."""
    src = ops_src(lake, build_id, "release_changes")
    if src is None:
        return None
    return con.execute(
        f"select count(distinct item) from {src} where table_name = 'public_coffee' and change <> 'changed' "
        "and split_part(item, ':', 1) in (select unnest(?::varchar[]))",
        [roasters],
    ).fetchone()[0]


def registry_ids(lake: Lake, con, build_id: str) -> set[str] | None:
    """The registry's roasters as a build saw them (its release's dim_roaster: the seed and the lake's additions);
    None when the release has no dim_roaster to read."""
    f = quality.release_files(lake, build_id).get("dim_roaster")
    if not f:
        return None
    return {r[0] for r in con.execute(
        f"select roaster_id from read_parquet('{f.replace(chr(39), chr(39) * 2)}', hive_partitioning = false)").fetchall()}  # fmt: skip


def unlisted(lake: Lake, con, places: list[str]) -> list[str]:
    """Those of `places` in neither the lake's registry, the seed nor the discovery list: no probe or crawl would find
    them (registry.current adds a flagged place from `candidates` only)."""
    found = {r["roaster_id"] for r in load_seed()}
    for table in ("registry", "candidates"):
        try:
            found |= {r[0] for r in con.execute(
                f"select distinct roaster_id from {lake.scan(table)} where list_contains(?, roaster_id)", [places]
            ).fetchall()}  # fmt: skip
        except Exception as e:  # noqa: BLE001 - duckdb.IOException; the table has no files yet
            if not (no_files(e) or "HTTP 404" in str(e)):
                raise
    return [p for p in places if p not in found]


def to_json(value: Any) -> str:
    return json.dumps(value, default=str)


def prefilter_eval(lake: Lake, con, build_id: str) -> dict:
    """A draft build's census of its keyword filter change (ops eval_prefilter and eval_prefilter_summary): the
    counts per direction, and the excluded products the owner reviews over 50 (Claude calls them coffee, or has no
    verdict). `recorded` False: the build has neither table (built before them, or its report step failed)."""
    rows_src, sum_src = (
        ops_src(lake, build_id, "eval_prefilter"),
        ops_src(lake, build_id, "eval_prefilter_summary"),
    )
    if rows_src is None or sum_src is None:
        return {"recorded": False, "summary": {}, "review": []}
    summary = {r["direction"]: r for r in _rows(con.execute(f"select * exclude (build_id) from {sum_src}"))}
    review = _rows(con.execute(
        f"select * exclude (build_id) from {rows_src} where direction = 'excluded' and claude in ('coffee', "
        "'no_verdict') order by claude, roaster_id, title, coffee_id"))  # fmt: skip
    for r in review:
        r["url"] = safe_url(r["url"])
    return {"recorded": bool(summary), "summary": summary, "review": review}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """The Wilson score interval for k of n (95% at z = 1.96)."""
    if not n:
        return 0.0, 1.0
    p, z2 = k / n, z * z
    centre, half = (
        (p + z2 / (2 * n)) / (1 + z2 / n),
        z * ((p * (1 - p) / n + z2 / (4 * n * n)) ** 0.5) / (1 + z2 / n),
    )
    return max(0.0, centre - half), min(1.0, centre + half)


def wilson_weighted(strata: list[tuple[int, int, int]], z: float = 1.96) -> tuple[float, float, float]:
    """A stratified share and its Wilson 95% interval (CLAUDE.md step 7: weights by stratum size). `strata`: one
    (size, answered, positive) per stratum. The share is each answered stratum's share weighted by its size; the
    interval is Wilson's at that share with Kish's effective sample size, sum(N_h)^2 / sum(N_h^2 / n_h). Strata with
    nothing answered drop out (their weight goes to the others)."""
    used = [(n_h, a, k) for n_h, a, k in strata if a > 0 and n_h > 0]
    total = sum(n_h for n_h, _a, _k in used)
    if not total:
        return 0.0, 0.0, 1.0
    p = sum(n_h / total * k / a for n_h, a, k in used)
    n_eff = total * total / sum(n_h * n_h / a for n_h, a, _k in used)
    z2 = z * z
    centre = (p + z2 / (2 * n_eff)) / (1 + z2 / n_eff)
    half = z * ((p * (1 - p) / n_eff + z2 / (4 * n_eff * n_eff)) ** 0.5) / (1 + z2 / n_eff)
    return p, max(0.0, centre - half), min(1.0, centre + half)


def prefilter_checks(lake: Lake, con, days: int = 28) -> dict[str, dict]:
    """The weekly check of the published keyword filters (verdict.SHADOW_SAMPLE): for each filter, the versions it
    excluded that were sent to Claude anyway in the last `days`, how many Claude answered coffee or not coffee (an
    unsure answer isn't counted as either), and the share it called coffee, weighted by store: the sample takes about
    the same number from each store, so each (week, store) stratum is weighted by how many versions the filter
    excluded there that week (stratum_size). A random sample, so the share is an estimate, with its interval."""

    def read() -> dict[str, dict]:
        rows = con.execute(
            f"""with s as (select * from {lake.scan("prefilter_samples")}
                           where sampled_at >= now() - to_days(?::int)),
                    v as (select input_hash, model, definition, label from {lake.scan("verdicts")}
                          qualify row_number() over (partition by input_hash, model, definition
                                                     order by decided_at desc) = 1)
                select s.prefilter, s.run_date, s.roaster_id, max(coalesce(s.stratum_size, 1)) as size,
                       count(distinct s.input_hash) as sampled,
                       count(distinct s.input_hash) filter (where v.label in ('coffee', 'not_coffee')) as answered,
                       count(distinct s.input_hash) filter (where v.label = 'coffee') as coffee
                from s left join v using (input_hash, model, definition) group by 1, 2, 3""",
            [days],
        ).fetchall()
        by: dict[str, list] = {}
        for name, _week, _roaster, size, sampled, answered, coffee in rows:
            by.setdefault(name, []).append((int(size), int(sampled), int(answered), int(coffee)))
        out = {}
        for name, st in by.items():
            share, lo, hi = wilson_weighted([(n_h, a, k) for n_h, _s, a, k in st])
            out[name] = {"sampled": sum(x[1] for x in st), "answered": sum(x[2] for x in st),
                         "coffee": sum(x[3] for x in st), "share": share, "low": lo, "high": hi,
                         "strata": len(st)}  # fmt: skip
        return out

    return _empty_ok(read, {})
