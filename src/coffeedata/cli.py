"""coffeedata command line. Every command appends to the lake; `publish` ships staged files to a remote lake."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from .lake import Lake, new_batch_id, remote_folders
from .ratelimit import SHOPIFY_RPS

if TYPE_CHECKING:
    from . import roaster_list

# fct_shot and mart_bag are personal: they go to the private lake's marts/ only, never to the public export.
DBT_TARGET = Path("dbt/target")
SERVED_DB = Path("build/served.duckdb")  # the served release's tables, for the public export and the site
# The weekly fallback's crawl (both ingest passes) stops starting roasters this many minutes after the run starts, so
# enrichment, classify (which waits up to 45 minutes for Claude's batches), the build and the export still fit in the
# workflow's 240-minute limit (.github/workflows/weekly.yml). Roasters left unfetched wait for a re-run, which resumes.
WEEKLY_CRAWL_MIN = 150.0
# crawl-retry without a connector stops starting stores here, under the same 240-minute limit as the crawls.
CRAWL_RETRY_MIN = 225.0
DISCOVER_SOURCES = ("osm", "overture")  # the order the discover job runs them: the smaller one first
MARTS = ["dim_coffee", "dim_roaster", "mart_market", "fct_price_event", "fct_shot", "mart_bag"]


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _run_date(value: str) -> str:
    """argparse type for --run-date: a clean usage error instead of a traceback."""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}") from None


def _positive_float(value: str) -> float:
    """argparse type for a rate: a usage error up front, not a ValueError after the lake is opened."""
    try:
        x = float(value)
    except ValueError:
        x = 0.0
    if not x > 0:
        raise argparse.ArgumentTypeError(f"not a positive number: {value!r}")
    return x


def _print(obj: object) -> None:
    print(json.dumps(obj, indent=1, default=str))


def cmd_init(args: argparse.Namespace) -> None:
    """Create the lake. For hf:// this creates the dataset repo (private unless --public), adds the dataset
    card, and publishes the empty table schemas. Safe to re-run."""
    lake = Lake()
    if not lake.remote:
        print(f"local lake ready at {lake.url}")
        return
    from huggingface_hub import HfApi

    repo_id = lake.url.removeprefix("hf://datasets/").split("@")[0]
    api = HfApi(token=os.environ.get("HF_TOKEN"))
    url = api.create_repo(repo_id, repo_type="dataset", private=not args.public, exist_ok=True)
    card = Path("docs/DATASET_CARD.md")
    if card.exists():
        api.upload_file(
            path_or_fileobj=str(card),
            path_in_repo="README.md",
            repo_id=repo_id,
            repo_type="dataset",
            commit_message="dataset card",
        )
    print(
        f"dataset {url} ready ({'public' if args.public else 'private'}); "
        f"published {lake.publish('init: table schemas', schemas=True)} schema files"
    )


def _error(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"[:500]


def _known_roasters(lake: Lake) -> set[str]:
    """Every roaster_id in the seed or the lake's registry, before this source's rows: what "new" is measured against.
    A source run after another in the same execution (Overture after OSM) counts the first one's roasters as known,
    so the run's new roasters are the sum of `new` over its sources, not one source's figure."""
    from . import registry

    con = lake.connect()
    sql = f"""select roaster_id from read_csv(?, header = true, all_varchar = true)
              union select roaster_id from {lake.scan("registry")} where roaster_id is not null"""
    return {r[0] for r in con.execute(sql, [str(registry.SEED)]).fetchall()}


def _discover_done(lake: Lake, week: str, source: str) -> bool:
    """Cloud Run's retry of this execution (CLOUD_RUN_TASK_ATTEMPT > 0): did an earlier attempt record `source`
    already? Its rows are in staging or the dataset, so the retry doesn't record (or ask Overpass for) them again."""
    from . import control

    return any(r["status"] == "done" for r in control.this_execution(lake, week, "discover", source))


def discover_source(
    lake: Lake,
    source: str,
    release: str | None = None,
    states: list[str] | None = None,
    week: str | None = None,
) -> dict:
    """Record one open dataset's roasters in the registry, with a job_manifests start and end row (job discover,
    connector = the source) under `week` (default: this week's Monday), as every pipeline job has. Raises, after the
    end row says `failed`, when the source gave nothing usable: Overture's scan found no roaster, or Overpass left
    more than half the states unanswered (an outage; the states it did answer are still recorded)."""
    from . import connectors, control, discover

    week = week or connectors.week_of(_today())
    if _discover_done(lake, week, source):
        print(f"{source}: already recorded by an earlier attempt of this execution", file=sys.stderr)
        return {"source": source, "skipped": True}
    started = control.execution() | {"release": release, "states": states}
    job = control.start(lake, "discover", week, source, detail=started)
    try:
        failed: list[str] = []
        outage = None
        places: list[dict] = []
        if source == "overture":
            release = release or discover.overture_latest_release()
            found, places = discover.overture_places(release)
            # ~3,100 in October 2026: none means the scan or Overture's schema broke, not "no roasters"
            if not found:
                raise RuntimeError(f"Overture {release}: the scan found no roasters")
        else:
            asked = states or discover.US_STATES
            found = discover.osm(asked, failed=failed)
            if 2 * len(failed) > len(asked):
                outage = f"Overpass left {len(failed)} of {len(asked)} states unanswered (an outage?)"
        try:
            known: set[str] | None = _known_roasters(lake)
        except Exception as e:  # noqa: BLE001 - only the "new" count needs it; the rows are recorded either way
            logging.warning("couldn't read the known roasters (%s); not counting new ones", _error(e))
            known = None
        now = datetime.now(UTC).replace(microsecond=0)
        rows = [r | {"added_at": now, "opted_out": False} for r in found]
        key = (release or "latest") if source == "overture" else _today()
        batch = new_batch_id()
        path = lake.write("registry", f"registry/source={source}/{key}-{batch}.parquet", rows)
        if (
            places
        ):  # the whole source list, for the admin's Sources page: recorded only, never fetched or crawled
            lake.write("candidates", f"candidates/source={source}/{key}-{batch}.parquet",
                       [r | {"added_at": now} for r in places])  # fmt: skip
    except BaseException as e:  # a crash, or an interrupt: the end row says the attempt failed
        control.finish(lake, job, "failed", detail=started | {"error": _error(e)})
        raise
    new = sorted({r["roaster_id"] for r in rows} - known) if known is not None else []
    out = {
        "source": source,
        "release": release if source == "overture" else None,
        "recorded": len(rows),
        "new": len(new) if known is not None else None,
        "new_sample": new[:20],
        "failed_states": failed,
        "places": len(places),
        "file": path.relative_to(lake.root).as_posix() if path else None,
    }
    control.finish(
        lake,
        job,
        "failed" if outage else "done",
        ok=len(rows),
        errors=len(failed),
        detail=started | out | ({"error": outage} if outage else {}),
    )
    # What Overpass did answer is recorded; the job fails so the owner hears of it and runs it again.
    if outage:
        raise RuntimeError(outage)
    if failed:  # a partial outage (half the states or fewer) ends `done`: say which states are missing
        logging.warning(
            "discover %s: Overpass didn't answer %d states: %s", source, len(failed), ", ".join(failed)
        )
    print(
        f"{source}: {len(rows)} roasters recorded, {out['new']} new (new ones are picked up by the next probe)"
        + (f"; Overpass didn't answer {', '.join(failed)}" if failed else "")
    )
    return out


def cmd_discover(args: argparse.Namespace) -> None:
    """Each source on its own: one that fails (Overpass down, Overture unreadable) is recorded as failed and the
    others still run. With --publish, each source's rows go to the dataset as soon as they're recorded, so a later
    source's failure (or the job's memory limit) never loses them. Exits non-zero if any source failed."""
    lake = Lake()
    sources = [args.source] if isinstance(args.source, str) else list(dict.fromkeys(args.source))
    failed = []
    for src in sources:
        try:
            discover_source(lake, src, args.release, args.states)
        except Exception as e:  # noqa: BLE001 - the other sources still run; the exit status says this one failed
            logging.error("discover %s failed: %s", src, _error(e))
            failed.append(src)
        if getattr(args, "publish", False) and lake.remote:
            try:
                print(f"published {lake.publish(f'discover {src}')} files to {lake.url}")
            except Exception as e:  # noqa: BLE001 - staged files stay and the job's final publish (or the next) sends them
                logging.error("publish after discover %s failed: %s", src, _error(e))
                failed.append(f"publish {src}")
    if failed:
        raise SystemExit(f"discover failed: {', '.join(failed)}")


def unreachable_backoff_days(failures: int, unreachable_days: int, stale_days: int) -> int:
    """How long an unreachable roaster waits between probes: `unreachable_days` after an ok probe (or the seed's),
    doubled for each failure since (7, 14, 28 days), never longer than `stale_days`, the wait every other roaster
    gets. failures: the probes that failed since the last ok one, plus the crawl runs that failed since it (a store
    whose home page answers the probe but whose catalog keeps refusing us backs off as well)."""
    return min(unreachable_days * 2 ** min(failures, 8), stale_days)


def probe_todo(states: list, run_date: str, stale_days: int, unreachable_days: int = 7) -> list[str]:
    """Roasters to probe: not opted out, and never probed or last probed more than `stale_days` before `run_date`; or
    unreachable (the crawl stopped trying it: registry STATE_SQL) and last probed longer ago than its backoff
    (unreachable_backoff_days). A probe that answers ok after its failed fetches puts an unreachable roaster back in
    the crawl; before, nothing re-probed one inside `stale_days`, and the seed's probe date (2026-10-26) kept 66
    roasters out of the 2026-11-16 run (probe todo 0). Never-probed ones (new from discovery) first, then the
    unreachable ones due, then the longest unprobed, so a run stopped by its deadline has asked the ones that most
    need it, and the next run carries on with the rest."""
    day = date.fromisoformat(run_date)
    cutoff = (day - timedelta(days=stale_days)).isoformat()

    def due_unreachable(s) -> bool:
        if s.status != "unreachable":
            return False
        failures = getattr(s, "failed_probes", 0) + getattr(s, "failed_runs", 0)
        wait = unreachable_backoff_days(failures, unreachable_days, stale_days)
        return (s.last_probed or "") <= (day - timedelta(days=wait)).isoformat()

    todo = [
        s
        for s in states
        if s.status != "opted_out" and ((s.last_probed or "") < cutoff or due_unreachable(s))
    ]
    todo.sort(
        key=lambda s: (
            s.last_probed is not None,
            not due_unreachable(s),
            s.last_probed or "",
            s.roaster.roaster_id,
        )
    )
    return [s.roaster.roaster_id for s in todo]


def cmd_probe(args: argparse.Namespace) -> None:
    """Probe stale roasters' sites. Each batch of results is written to the lake as it finishes, so a run that stops
    early (its deadline, a crash, Cloud Run's timeout) keeps what it probed, and the job's publish sends it. With
    --deadline-min it starts no roaster after that many minutes from its start; the rest wait for the next run
    (status `deadline` in its job_manifests end row)."""
    from . import connectors, control, discover, ingest, registry

    t0 = time.monotonic()
    lake = Lake()
    week = connectors.week_of(args.run_date)
    job = control.start(lake, "probe", week, detail=control.execution())
    files: list[str] = []

    def write(batch: list[dict]) -> None:
        path = lake.write_partition("probes", args.run_date, new_batch_id(), batch)
        if path:
            files.append(path.name)

    rows: list[dict] = []
    todo: list[str] = []
    states: list = []
    try:
        states = registry.current(lake)
        todo = probe_todo(states, args.run_date, args.stale_days, getattr(args, "unreachable_days", 7))
        if args.only:  # one domain, or several joined by commas (the admin's Pull now)
            todo = args.only.split(",")
        if args.sample:  # the same stable hash order ingest uses, so `weekly --sample` probes what it ingests
            todo = sorted(todo, key=ingest.sample_key)[: args.sample]
        # Read before the window is measured, so its time comes out of the window (from t0), never on top of it
        copies = ingest.robots_copies(lake, args.run_date)
        deadline_min = getattr(args, "deadline_min", None)
        left = None
        # A Cloud Run retry keeps the first attempt's window (it ends before the crawls). For a retry the window is
        # already measured up to now, from the first attempt's start, so this attempt's setup isn't taken off again;
        # a first attempt's window is the full deadline, less the setup since t0.
        if deadline_min is not None:
            window = connectors._window_left(lake, "probe", None, week, deadline_min)
            left = max(0.0, min(60 * window, 60 * deadline_min - (time.monotonic() - t0)))
        rows = discover.probe(
            todo,
            workers=args.workers,
            run_date=args.run_date,
            deadline_s=left,
            on_batch=write,
            robots_copies=copies,
        )
    except BaseException as e:  # what was written stays staged; the end row says the attempt failed
        control.finish(
            lake,
            job,
            "failed",
            todo=len(todo),
            detail=control.detail_of(job) | {"error": _error(e), "files": len(files)},
        )
        raise
    ok = sum(r["status"] == "ok" for r in rows)
    left_over = len(todo) - len(rows)
    # Probed roasters that are now aliases of another roaster's store (the state after this probe's rows, so the
    # crawl's own rule): never crawled or published. Only a report: a failure to read it never fails the probe.
    try:
        same = registry.same_store([r["roaster_id"] for r in rows], states, registry.current(lake))
    except Exception as e:  # noqa: BLE001
        logging.warning("probe: the same-store report failed: %s", e)
        same = {}
    detail = control.detail_of(job) | {
        "probed": len(rows),
        "by_status": dict(Counter(r["status"] for r in rows)),
        "same_store": same,
        "files": len(files),
        "minutes": round((time.monotonic() - t0) / 60, 1),
    }
    control.finish(
        lake,
        job,
        "deadline" if left_over else "done",
        todo=len(todo),
        ok=ok,
        errors=len(rows) - ok,
        skipped=left_over,
        detail=detail,
    )
    print(
        f"probed {len(rows)} of {len(todo)} roasters ({ok} reachable)"
        + (f"; deadline reached, {left_over} left for the next run" if left_over else "")
    )
    if detail["same_store"]:
        print(
            f"{len(detail['same_store'])} probed roaster(s) serve another roaster's store and are aliases of it "
            "(not crawled): " + ", ".join(f"{a} -> {b}" for a, b in list(detail["same_store"].items())[:20])
        )


def cmd_screen(args: argparse.Namespace) -> None:
    """Screen one state's discovery candidates (screen.py; docs/design/roaster-screen.md): robots.txt, the home
    page and the first page of products of each place that is due, recorded as raw rows. It decides nothing and adds
    nothing to the registry. Rows are written as they finish, so a run that stops early keeps what it screened. When
    too many sites refuse it, the run stops starting places, ends `stopped` and exits non-zero."""
    from . import control, registry, screen

    t0 = time.monotonic()
    lake = Lake()
    state = args.state.upper()
    job = control.start(lake, "screen", args.run_date, detail=control.execution() | {"state": state})
    todo: list[str] = []
    try:
        doc = registry.read_served(lake)
        todo = screen.select(lake, state, args.run_date, cap=args.max_places, doc=doc)
        if args.dry_run:
            out: dict = {"screened": 0, "left": len(todo), "by_status": {}, "files": 0, "stopped": None,
                         "breaker": screen.Breaker().report(), "products": 0}  # fmt: skip
        else:
            left = max(0.0, 60 * args.deadline_min - (time.monotonic() - t0))
            out = screen.run(lake, todo, state, args.run_date, workers=args.workers, deadline_s=left)
    except BaseException as e:  # what was written stays staged; the end row says the attempt failed
        control.finish(lake, job, "failed", todo=len(todo),
                       detail=control.detail_of(job) | {"error": _error(e)})  # fmt: skip
        raise
    ok = out["by_status"].get("ok", 0)
    detail = control.detail_of(job) | {
        "screened": out["screened"],
        "products": out["products"],
        "by_status": out["by_status"],
        "refusals": out["breaker"],
        "files": out["files"],
        "dry_run": bool(args.dry_run),
        "minutes": round((time.monotonic() - t0) / 60, 1),
    }
    if out["stopped"]:
        detail["stopped"] = out["stopped"]
    status = "stopped" if out["stopped"] else "deadline" if out["left"] and not args.dry_run else "done"
    control.finish(lake, job, status, todo=len(todo), ok=ok, errors=out["screened"] - ok,
                   skipped=out["left"], detail=detail)  # fmt: skip
    if args.dry_run:
        print(f"screen {state}: {len(todo)} places are due; nothing was requested (--dry-run)")
        return
    print(f"screen {state}: screened {out['screened']} of {len(todo)} places ({ok} answered)"
          + (f"; {out['left']} left for the next run" if out["left"] else ""))  # fmt: skip
    if out["stopped"]:
        b = out["breaker"]
        raise SystemExit(
            f"screen stopped: {b['counted']} of {b['places']} places refused us, above {b['share']:.0%}. "
            f"Challenges by edge: {json.dumps(b['by_edge'], sort_keys=True)}. Nothing was retried or worked around."
        )


def cmd_screen_verdicts(args: argparse.Namespace) -> None:
    """Claude's decisions on the places the roaster screen's rules left undecided (screen_verdict.py): collect the
    finished batches, then send what is pending, up to the week's cap. Collect first, as classify does, so a batch is
    stored before anything new is sent. A batch that couldn't be read back, results that came back errored, expired or
    canceled, or a refused submit, are named on one ERROR line each and fail the command (exit non-zero) after
    everything else is stored, as classify does since #209. Nothing
    here touches the build or the release: decisions reach only the ops table screen_scores."""
    from . import control, extract, screen_verdict

    lake = Lake()
    if args.dry_run:
        todo = screen_verdict.pending(lake, screen_verdict.model())
        today = datetime.now(UTC).date()
        cap = screen_verdict.weekly_cap() if args.cap is None else args.cap
        room = max(0, cap - screen_verdict.sent_this_week(lake, today))
        print(f"screen-verdicts: {len(todo)} places pending, {room} left in this week's cap; nothing was sent "
              "(--dry-run)")  # fmt: skip
        return
    if not extract.llm_enabled():
        raise SystemExit(
            "screen-verdicts needs Anthropic credentials (COFFEEDATA_ANTHROPIC_API_KEY, ANTHROPIC_API_KEY or "
            "ANTHROPIC_AUTH_TOKEN), the same key as classify's verdicts; nothing was sent"
        )
    job = control.start(lake, "screen-verdicts", args.run_date, detail=control.execution()
                        | {"model": screen_verdict.model(), "definition": screen_verdict.DEFINITION_VERSION})  # fmt: skip
    try:
        out: dict = {"collect": screen_verdict.collect(lake, args.run_date)}
        out["submit"] = screen_verdict.submit(lake, cap=args.cap)
    except BaseException as e:
        control.finish(lake, job, "failed", detail=control.detail_of(job) | {"error": _error(e)})
        raise
    unread: list[dict] = out["collect"].get("errors", [])
    failed: list[dict] = out["collect"].get("failed_results", [])
    err = out["submit"].get("error")
    control.finish(
        lake, job, "failed" if err or unread or failed else "done", detail=control.detail_of(job) | out
    )
    _print(out)
    problems = []
    if unread:
        named = ", ".join(
            f"{e['batch_id']} ({e['error']}"
            + (f", HTTP {e['http_status']}" if e.get("http_status") else "")
            + ")"
            for e in unread
        )
        print(json.dumps({"severity": "ERROR", "message": "screen-verdicts: batches not collected",
                          "batches": unread}))  # fmt: skip
        problems.append(f"Claude's screen decisions weren't collected for {len(unread)} batch(es): {named}. The next "
                        "run asks again; the build is not affected.")  # fmt: skip
    if failed:
        print(
            json.dumps({"severity": "ERROR", "message": "screen-verdicts: results failed", "batches": failed})
        )
        named = ", ".join(
            f"{f['batch_id']} ("
            + ", ".join(f"{f[k]} {k}" for k in screen_verdict.FAILED_RESULTS if f[k])
            + ")"
            for f in failed
        )
        problems.append(f"Claude's screen decisions failed in {len(failed)} batch(es): {named}. Those places are "
                        f"asked again, at most {screen_verdict.MAX_TRIES} times in all.")  # fmt: skip
    if err:
        problems.append(f"Claude's screen decision batch submit failed: {err}. The places stay pending.")
    if problems:
        raise SystemExit(" ".join(problems))


def cmd_pull(args: argparse.Namespace) -> None:
    """The admin's Pull now, as one job: probe the places, then a counted crawl of each one that answered with a
    storefront, on its platform's connector, into the week `--run-date` names (the admin picks the next week when
    this week's merge is done, so the next merge and build keep the data). Nothing else of the registry is asked."""
    from . import connectors, discover
    from .models import adapter_of

    lake = Lake()
    places = [p for p in args.only.split(",") if p]
    rows = discover.probe(places, workers=4, run_date=_today())
    lake.write_partition("probes", _today(), new_batch_id(), rows)
    found: dict[str, list[str]] = {}
    for r in rows:  # only a storefront this probe found: a place with no platform is never crawled
        if r["status"] == "ok" and r.get("platform"):
            found.setdefault(adapter_of(r["platform"]), []).append(r["roaster_id"])
    print(f"pull: probed {len(rows)} places, {sum(map(len, found.values()))} with a storefront")
    for connector, ids in sorted(found.items()):
        _print(connectors.crawl(lake, connector, args.run_date, only=",".join(sorted(ids))))


def cmd_ingest(args: argparse.Namespace) -> None:
    from . import ingest

    lake = Lake()
    states, mode = ingest.select_states(lake, args.run_date, args.only, args.sample, args.retry_failed)
    print(f"ingesting {len(states)} roasters for run {args.run_date}", file=sys.stderr)
    deadline_min = getattr(args, "deadline_min", None)
    _print(
        ingest.run(
            lake,
            states,
            args.run_date,
            workers=args.workers,
            mode=mode,
            shopify_rps=args.shopify_rps,
            **({} if deadline_min is None else {"deadline_s": 60 * deadline_min}),
        )
    )


def cmd_crawl(args: argparse.Namespace) -> None:
    from . import connectors

    out = connectors.crawl(
        Lake(),
        args.connector,
        args.run_date,
        args.deadline_min,
        rps=args.rps,
        part=args.slice,
        salt=args.salt,
        only=args.only,
        test=getattr(args, "test", None),
    )
    _print(out)
    # A crawl stopped by its deadline is a finished job, not a failed one: it exits 0, and its job_manifests end row
    # says `deadline` with the count left (a resume slot or crawl-retry picks them up). A non-zero exit would make
    # Cloud Run start another attempt that re-asks the stores that already refused.
    if out.get("skipped_deadline"):
        print(
            f"crawl {args.connector}: deadline reached, {out['skipped_deadline']} roasters left",
            file=sys.stderr,
        )
    # the deadline's other stops (connectors.end_status), whether or not they left a partial catalog
    stops = [
        (out.get("stopped_deadline") or 0, "fetches stopped mid-catalog"),
        (out.get("parked_at_deadline") or 0, "blocked stores parked for crawl-retry"),
        (out.get("not_retried_at_deadline") or 0, "stores not retried: their wait ends past it"),
    ]
    if any(n for n, _ in stops):
        print(
            f"crawl {args.connector}: deadline reached, "
            + ", ".join(f"{n} {what}" for n, what in stops if n),
            file=sys.stderr,
        )
    if out.get("partial"):  # ok fetches that read only part of a catalog (fetches.partial; RUNBOOK §5.3)
        every = out.get("partial_every_week") or []
        print(
            f"crawl {args.connector}: {out['partial']} catalogs read in part"
            + (f"; partial every week: {', '.join(every)}" if every else ""),
            file=sys.stderr,
        )


TEST_HELP = (
    "a test crawl (the admin's Jobs page): write to its own test=<id> sub-partition of the week, which the merge "
    "never reads, so it never counts as the week's crawl"
)


def _draft_id(v: str) -> str:
    from .decisions import SNAPSHOT_ID

    if not SNAPSHOT_ID.fullmatch(v):
        raise argparse.ArgumentTypeError("a draft id is 1-64 lowercase letters, digits and dashes")
    return v


def _test_id(v: str) -> str:
    from .connectors import TEST_ID

    if not TEST_ID.fullmatch(v):
        raise argparse.ArgumentTypeError("a test id is 1-40 lowercase letters, digits and dashes")
    return v


def cmd_merge(args: argparse.Namespace) -> None:
    """Refuses to start over an earlier merge attempt of the week that failed or never ended (still running, or
    dead part-way): redoing it is the owner's call (chain.refuse_unfinished), so the job has no automatic retry."""
    from . import chain, connectors

    lake = Lake()
    try:
        chain.refuse_unfinished(lake, args.run_date, "merge")
    except chain.PreconditionFailed as e:
        raise SystemExit(str(e)) from None
    _print(connectors.merge(lake, args.run_date))


def cmd_crawl_retry(args: argparse.Namespace) -> None:
    from . import ingest

    lake, run_date = Lake(), args.run_date
    if getattr(args, "test", None) and not args.connector:
        raise SystemExit("crawl-retry --test needs --connector")
    if args.connector:  # design B: the connector's own partition, its job_manifests rows and the crash guard
        from . import connectors

        _print(
            connectors.crawl_retry(
                lake,
                args.connector,
                run_date,
                workers=args.workers,
                deadline_min=args.deadline_min,
                test=getattr(args, "test", None),
            )
        )
        return
    states, resume = ingest.select_parked(lake, run_date)
    print(f"resuming {len(states)} parked stores for run {args.run_date}", file=sys.stderr)
    _print(
        ingest.run(
            lake,
            states,
            run_date,
            workers=args.workers,
            mode="retry_failed",
            resume=resume,
            deadline_s=60 * (args.deadline_min or CRAWL_RETRY_MIN),
        )
    )


def cmd_fetch_health(args: argparse.Namespace) -> None:
    """The fetch-health check (fetchhealth.py): did each fetch return a catalog of about the right size. Exits
    non-zero on a systemic fetch problem not already found by an earlier check this week, which fails the Cloud Run
    execution and emails the owner once per finding; per-roaster problems only go on its list."""
    from . import fetchhealth

    out = fetchhealth.run(Lake(), args.run_date, force=args.force)
    _print(out)
    if out.get("alert"):
        # One structured line, so the execution's log names the problem at ERROR severity.
        print(
            json.dumps(
                {
                    "severity": "ERROR",
                    "message": "fetch-health: systemic fetch failure",
                    "systemic": out["systemic"],
                }
            )
        )
        raise SystemExit(f"fetch-health {out['run_date']}: systemic: {json.dumps(out['alert'])}")
    if out.get("systemic"):  # found again by a later pass's check: already alerted this week, logged only
        print(json.dumps({"severity": "WARNING", "message": "fetch-health: systemic, already alerted this week",
                          "systemic": out["systemic"]}))  # fmt: skip


def _precondition(lake: Lake, day: str | None = None, default_jobs: str | None = None) -> dict | None:
    """The Tuesday chain's precondition (chain.py, issue #84): go on only once the jobs before this one are done
    for the week, waiting until its deadline; otherwise exit non-zero, so the Cloud Run execution fails and its
    alert emails the owner. None when this process has no precondition (COFFEEDATA_AFTER_JOB unset, no default).
    A check that doesn't pass, for any reason, also stops the commands after it in the same execution."""
    from . import chain

    day = day or _today()
    try:
        chain.refuse_after_failed(day)
        return chain.check(lake, day, default_jobs)
    except chain.PreconditionFailed as e:
        chain.mark_failed(day, str(e))
        raise SystemExit(str(e)) from None
    except BaseException as e:
        chain.mark_failed(day, f"{type(e).__name__}: {e}")
        raise


def cmd_enrich_week(args: argparse.Namespace) -> None:
    """After the week's merge, always: it waits for it until the job's deadline, then fails (it used to print
    `waiting` and exit 0, which skipped a week's enrichment without an alert)."""
    from . import connectors

    lake = Lake()
    pre = _precondition(lake, args.run_date, default_jobs="merge")
    # The precondition has checked the merge (or the owner skipped it): no second, unguarded read of it here.
    out = connectors.enrich_week(
        lake, args.run_date, args.limit, submit=args.submit, require_merge=pre is None
    )
    _print(out | {"precondition": pre})


def cmd_egress_check(args: argparse.Namespace) -> None:
    from . import control
    from .lake import retry_transient

    flags = retry_transient(control.egress_flags, Lake())
    _print({"flagged": flags})
    if flags:
        raise SystemExit(f"egress: {len(flags)} IP(s) refused on >8% of first contacts two runs in a row")


def cmd_enrich(args: argparse.Namespace) -> None:
    from . import enrich, extract

    if not extract.llm_enabled():
        print("no Anthropic credentials; rules-only enrichment")
        return
    lake = Lake()
    _print(
        {
            "collect": enrich.collect(lake, args.run_date),
            "enrich": enrich.run(lake, args.limit, args.run_date),
        }
    )


def cmd_classify(args: argparse.Namespace) -> None:
    """Claude's verdicts (verdict.py): collect finished batches, submit what's pending, optionally wait for it."""
    import time

    from . import verdict

    # Fails (non-zero, naming what is missing) unless rules only is explicitly allowed: a skipped classify once
    # left every release to the rules alone without anyone noticing.
    if not verdict.require(getattr(args, "allow_rules_only", False)):
        print(
            "rules only (explicitly allowed): no COFFEEDATA_VERDICT_MODEL or Anthropic credentials; nothing to do"
        )
        return
    from . import connectors, control

    lake = Lake()
    # In the weekly build job, classify is the first step: it waits here for the week's merge and enrichment, so
    # the verdicts are submitted for the whole week's products, not for a half-merged one. The week is today's,
    # as the build's check is, whatever --run-date either is given.
    _precondition(lake)
    # The control plane's start and end rows (job classify), for the week the verdicts are for.
    job = control.start(lake, "classify", connectors.week_of(args.run_date or _today()),
                        detail={"model": verdict.model(), **control.execution()})  # fmt: skip
    try:
        only = None
        if getattr(args, "prefilter_build", None):
            # A draft's review (the admin's Classify these): exactly the versions its build's census lists as taken
            # out by a new filter with no verdict, still pending (verdict.review_rows).
            only = verdict.review_rows(lake, verdict.model() or "", args.prefilter_build)
        out: dict = {"collect": verdict.collect(lake, args.run_date),
               "submit": verdict.submit(lake, args.limit, only=only, run_date=args.run_date)}  # fmt: skip
        # The batches the latest collect couldn't read (each collect asks about every open batch again, so a later
        # one that reads them clears this).
        unread: list[dict] = out["collect"].get("errors", [])
        deadline = time.monotonic() + args.wait * 60
        # Wait for this run's batches only; whatever is still running is collected by the next run.
        waiting = set(out["submit"].get("batch_ids", []))
        while waiting and time.monotonic() < deadline:
            time.sleep(60)
            # One failed read of the lake (a 429, a timeout) never ends the wait: it is logged and counted, and the
            # next minute tries again. At the deadline classify goes on with what it collected.
            try:
                got = verdict.collect(lake, args.run_date)
                unread = got.get("errors", [])
                out["collect_after_wait"] = got["collected"] + out.get("collect_after_wait", 0)
                waiting &= verdict.open_batch_ids(lake)
            except Exception as e:  # noqa: BLE001 - the lake's and the API's errors; the wait only retries
                out["wait_read_failures"] = out.get("wait_read_failures", 0) + 1
                logging.warning("classify: a read during the wait failed, retrying next minute: %s", e)
        if waiting:
            # The wait ran out: the build after this classifies those versions by the rules, counts them in its
            # record (verdicts_in_flight), and verdicts_cover_catalog still judges the share. The next run collects
            # them.
            out["still_open"] = sorted(waiting)
            print(
                f"classify: {len(waiting)} verdict batch(es) still open after {args.wait} min; the build uses the "
                "stored verdicts and the rules for the versions awaiting one",
                file=sys.stderr,
            )
        if unread:
            out["collect_failed"] = unread
    except BaseException as e:  # a crash, or an interrupt in the wait: the end row says the attempt failed
        control.finish(lake, job, "failed", detail=control.detail_of(job) | {"error": _error(e)})
        raise
    # The end row says failed whenever classify itself is about to fail: a refused submit, or (from main) a batch
    # that couldn't be collected.
    err = out["submit"].get("error")
    control.finish(lake, job, "failed" if err or unread else "done", detail=control.detail_of(job) | out)
    _print(out)
    problems = []
    if err:
        # A rejected key or an API outage leaves this week's new versions without verdicts. Fail like a missing
        # model or key, so the build job's execution fails and emails; the build still runs on the stored verdicts.
        problems.append(
            f"Claude's verdict batch submit failed: {err}. This week's new product versions have no verdicts yet "
            "(docs/ingestion/RUNBOOK.md, verdicts)."
        )
    if unread:
        # The same for a batch that couldn't be read back: its verdicts aren't stored, and a collect that only
        # logged this let a batch sit open for weeks. One structured line, so the execution's log names the batch
        # and the reason at ERROR severity; then fail, so the build job's alert emails. The build still runs.
        named = ", ".join(
            f"{e['batch_id']} ({e['error']}"
            + (f", HTTP {e['http_status']}" if e.get("http_status") else "")
            + ")"
            for e in unread
        )
        print(json.dumps({"severity": "ERROR", "message": "classify: verdict batches not collected",
                          "batches": unread}))  # fmt: skip
        problems.append(
            f"Claude's verdict batch collect failed for {len(unread)} batch(es): {named}. Their verdicts are not "
            "stored; the build uses the stored verdicts and the rules, and the next classify asks again "
            "(docs/ingestion/RUNBOOK.md, verdicts)."
        )
    if problems:
        raise SystemExit(" ".join(problems))


def cmd_eval_classifier(args: argparse.Namespace) -> None:
    """Score a verdict model on the labeled sets in tests/fixtures (synchronous calls), or write its predictions
    for a sealed set without seeing any labels."""
    from . import verdict

    if args.predict:
        rows = json.loads(Path(args.predict).read_text())
        usage: dict[str, int] = {}
        preds = verdict.judge(rows, args.model, usage=usage)
        Path(args.out).write_text(json.dumps({r["id"]: preds[i] for i, r in enumerate(rows)}))
        print(f"wrote {len(preds)} predictions to {args.out}; token usage {usage}")
        return
    labeled = [json.loads(line) for line in Path(args.labels).read_text().splitlines()]
    for name in args.sets.split(","):
        rows = [r for r in labeled if r["set"] == name]
        rows = [r | {"body_text": r["body"]} for r in rows]
        usage = {}
        preds = verdict.judge(rows, args.model, usage=usage)
        wrong = sum(preds[i] != (r["label"] == "coffee") for i, r in enumerate(rows))
        print(
            f"{name}: {1 - wrong / len(rows):.1%} ({wrong} wrong of {len(rows)}) with {args.model}; tokens {usage}"
        )


def dbt_build(
    lake: Lake,
    db: Path,
    extra_vars: dict | None = None,
    select: list[str] | None = None,
    target: Path | None = None,
    extra_roots: tuple[str, ...] = (),
    flags: tuple[str, ...] = (),
) -> tuple[bool, list[dict]]:
    """Build every model and seed, then run every test, so a failed check never stops a model from being built.
    Returns whether every step passed, and each step's run_results.json (dbt overwrites the file per command).
    dbt's unit tests check SQL logic over hand-written rows, not this lake's data, so they run in `make test`.
    select, target, extra_roots and flags are for `fetch-health`: only the nodes it names, its own target folder (the
    weekly build's artifacts are left alone), more lake roots to read (its copy of the unmerged crawl output) and
    more dbt flags."""
    from . import quality, registry, rules, screen_verdict, shots, verdict

    roots = [str(lake.root), *extra_roots] + ([lake.url] if lake.remote else [])
    folders = remote_folders(lake.url) if lake.remote else None
    db.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ | {"COFFEEDATA_DB": str(db)}
    dbt_vars = json.dumps(
        {
            "lake_roots": roots,
            # Remote folders that exist: a table with none yet is read from staging alone (a 404 otherwise).
            "remote_folders": sorted(folders) if folders is not None else None,
            "max_failures": registry.MAX_FAILURES,
            "owner_user_id": shots.owner_user_id(),
            "verdict_model": verdict.model() or "",
            "verdict_definition": verdict.DEFINITION_VERSION,
            "screen_verdict_model": screen_verdict.model(),
            "screen_verdict_definition": screen_verdict.DEFINITION_VERSION,
            # verdicts_cover_catalog: fails a build with no verdict model, or too few listed coffees decided by
            # one, unless rules only is explicitly allowed (cmd_build's --allow-rules-only overrides this).
            "require_verdicts": not verdict.rules_only_allowed(lake.url),
            "coverage_claims": quality.coverage_claims(strict=False),  # never stops a build
            "rules": rules.dbt_var(None),  # cmd_build passes the snapshot's settings
        }
        | (extra_vars or {})
    )
    passed, results = True, []
    where = ["--target-path", str(target.resolve())] if target else []
    target = target or DBT_TARGET  # read here, not as a default: tests point DBT_TARGET elsewhere
    (target / "manifest.json").unlink(missing_ok=True)
    picked = ["--select", *select] if select else []
    # Report-only nodes (tag report_only: release_changes and its tests) run after the gate, in a step of their own
    # whose outcome is logged and never decides `passed`, so a report can't hold back a release.
    report_only = [] if select else ["tag:report_only+"]
    for step in (
        ["build", *picked, "--exclude", "resource_type:test", "resource_type:unit_test", *report_only],
        ["test", *picked, "--exclude", "resource_type:unit_test", *report_only],
    ):
        # A step that crashes before writing its results must not be recorded with the previous step's.
        (target / "run_results.json").unlink(missing_ok=True)
        r = subprocess.run(
            [
                "dbt",
                *step,
                "--project-dir",
                "dbt",
                "--profiles-dir",
                "dbt",
                *where,
                *flags,
                "--vars",
                dbt_vars,
            ],
            env=env,
        )
        passed = passed and r.returncode == 0
        try:
            results.append(json.loads((target / "run_results.json").read_text()))
        except (OSError, ValueError):
            results.append({})
    if report_only:
        r = subprocess.run(
            ["dbt", "build", "--select", *report_only, "--exclude", "resource_type:unit_test",
             "--project-dir", "dbt", "--profiles-dir", "dbt", *where, *flags, "--vars", dbt_vars],
            env=env,
        )  # fmt: skip
        if r.returncode != 0:
            logging.warning(
                "the report-only step (release_changes) failed; the build's verdict doesn't depend on it"
            )
    return passed, results


def cmd_build(args: argparse.Namespace) -> bool:
    """Build, check, and record the build either way. Only a build whose checks all pass replaces the current
    marts (what the site, the app, the public export and the MCP tools other than run_sql read); a failing one is still kept, with its results and a
    copy of its catalog marts, for `build-diff`. Returns whether the checks passed. The control plane gets a start
    and an end row (job build): done when it passed and was served, failed when its checks failed or it crashed."""
    from . import control, quality, verdict

    # A rules-only override is refused on a remote lake (verdict.refuse_on_remote), before any work.
    override = verdict.rules_only_override(getattr(args, "allow_rules_only", False))
    lake = Lake()
    # The weekly build job only (COFFEEDATA_AFTER_JOB): no build of a week whose merge and enrichment aren't done,
    # and none after a classify whose own check didn't pass. Before the merge the lake's latest run is still last
    # week's, which could pass and be served again.
    _precondition(lake)
    db = Path(args.db)
    if db.exists():
        db.unlink()  # derived: always rebuilt from the lake
    # The run the checks judge: the one named, or the latest in the lake, so a rebuild between weekly runs (the
    # site, the app) checks the last real run instead of an empty "today". Freshness is measured against today.
    run_date = getattr(args, "run_date", None) or quality.latest_run(lake) or _today()
    build_id = new_batch_id()  # every release table carries it as release_build_id
    draft = getattr(args, "draft", None)
    job = control.start(lake, "build", run_date, detail={"build_id": build_id, **control.execution()}
                        | ({"draft": draft} if draft else {}))  # fmt: skip
    try:
        passed = _build(args, lake, db, run_date, build_id, override)
    except BaseException as e:  # a crash, or a SystemExit or interrupt: the end row says the attempt failed
        control.finish(lake, job, "failed", detail=control.detail_of(job) | {"error": _error(e)})
        raise
    control.finish(
        lake, job, "done" if passed else "failed", detail=control.detail_of(job) | {"passed": passed}
    )
    return passed


def _snapshot(args: argparse.Namespace, lake: Lake, served: str | None) -> dict | None:
    """The decisions snapshot this build applies: the one named (`--snapshot`, a draft's), else the served build's,
    read from its builds row (so the weekly build needs no bucket and no database). Fails closed: a snapshot that
    can't be read or doesn't match its digest stops the build, never builds as if there were no decisions."""
    from . import decisions, quality

    if getattr(args, "snapshot", None):
        return decisions.load(args.snapshot, args.snapshot_sha256 or "")
    pinned = quality.build_snapshot(lake, served) if served else None
    if pinned is None:
        return None
    return decisions.verified(pinned["doc"], pinned["snapshot_id"], pinned["sha256"] or "")


def _build(
    args: argparse.Namespace, lake: Lake, db: Path, run_date: str, build_id: str, override: str | None
) -> bool:
    from . import decisions, quality, rules, verdict

    extra: dict = {"as_of_run": run_date, "today": _today(), "build_id": build_id}
    served_release = quality.served(lake)
    served = (served_release or {}).get("build_id")
    draft = getattr(args, "draft", None)
    try:
        snap = _snapshot(args, lake, served)
    except decisions.SnapshotError as e:
        raise SystemExit(f"build: {e}") from e
    recorded: list[dict] = []
    if draft:
        recorded.append({"kind": "draft", "unique_id": draft})
    extra["rules"] = rules.dbt_var(
        decisions.settings_of(snap)
    )  # the snapshot's rule settings, else the defaults
    extra["source_roasters"] = decisions.source_roasters(
        snap
    )  # places flagged roasters: stg_registry adds them
    extra["not_roasters"] = decisions.not_roasters(snap)  # flagged not a roaster: stg_registry drops them
    # The owner's chain flags (Sources), over the store count either way: int_roaster_state reads them in place of
    # its seed. A snapshot from before chain flags carries none, and dbt keeps reading the seed.
    if (chains := decisions.chain_flags(snap)) is not None:
        extra["chain_flags"] = chains
    # The keyword filters: this build's (its snapshot's) and the served build's, so eval_prefilter can tell what a
    # change moves. A build without --snapshot already applies the served snapshot, so it is its own baseline. A
    # draft reads the served one; if that can't be read (a lake error, a bad snapshot), there is no baseline and
    # eval_prefilter lists every filter's exclusions as new: more to review, never less. Logged, never fatal.
    baseline_doc = snap
    if getattr(args, "snapshot", None):
        try:
            baseline_doc = _snapshot(argparse.Namespace(), lake, served)
        except Exception as e:  # noqa: BLE001 - the lake's IO errors vary (duckdb, fsspec, OSError); none is fatal
            logging.warning("the served snapshot wasn't read for eval_prefilter's baseline: %s", _error(e))
            baseline_doc = None
    extra["prefilter_path"] = str(
        decisions.write_prefilter(snap, baseline_doc, db.parent / "prefilter.parquet")
    )
    if snap is not None:
        extra["decisions_path"] = str(decisions.write_parquet(snap, db.parent / "decisions.parquet"))
        recorded.append({"kind": "snapshot", "unique_id": snap["snapshot_id"], "checksum": decisions.digest(snap),
                         "rows": len(snap["decisions"]), "payload": json.dumps(snap, sort_keys=True)})  # fmt: skip
    if (
        served
    ):  # the volume check compares with what customers get now, which after a rollback isn't the newest
        extra["baseline_build"] = served
        # release_changes reconciles this build's public tables against the served release's, from local copies:
        # a read that fails is retried, then reported (previous_release_status), never a failed build.
        previous, status = quality.stage_previous_release(lake, served, db.parent / "previous_release")
        extra |= {
            "previous_release": previous,
            "previous_release_status": status,
            "previous_release_run_date": str((served_release or {}).get("run_date") or ""),
        }
    # The named switch that lets this build pass without checked verdicts (None in production), recorded with it.
    if override:
        extra["require_verdicts"] = False
        print(
            f"verdicts: rules only, allowed by {override}; this release is recorded as such", file=sys.stderr
        )
    try:  # only a count for the record: a failed read never stops the build
        in_flight: int | None = verdict.in_flight(lake)
    except Exception as e:  # noqa: BLE001 - duckdb errors; duckdb is imported lazily
        logging.warning("verdicts in flight not counted: %s", e)
        in_flight = None
    if in_flight:  # classify's wait ran out: those versions are classified by the rules this week
        print(
            f"verdicts: {in_flight:,} product versions still await Claude's verdict; this build classifies them by "
            "the rules (verdicts_cover_catalog judges the share), and the next build collects them",
            file=sys.stderr,
        )
    if getattr(args, "accept_volume_change", False):
        extra["volume_tolerance"] = 1e9  # this build passes and becomes the next one's baseline
        # It skips the anomaly bands too, and records accepted_volume_change, so their history restarts at it.
        extra["accept_volume_change"] = True
    started = time.monotonic()
    passed, results = dbt_build(lake, db, extra)
    took = time.monotonic() - started
    try:  # the published coverage, against this build: only a report, so it never stops the build's record
        claim_lines = quality.coverage_claim_messages(db)
    except Exception as e:  # e.g. a partial coffee.duckdb after a crashed dbt step
        logging.warning("coverage claims not reported: %s", e)
        claim_lines = []
    for line in claim_lines:
        print(f"coverage claim: {line}", file=sys.stderr)
    try:  # the python_readers_agree_on_tags test fails the build on these; this shows which products
        parity_lines = quality.tag_parity_messages(db)
    except Exception as e:
        logging.warning("tag parity not reported: %s", e)
        parity_lines = []
    for line in parity_lines:
        print(f"tag parity: {line}", file=sys.stderr)
    try:  # the release notes: what this build changes against the served release, per reason; only a report
        for line in quality.release_notes(db):
            print(f"release notes: {line}", file=sys.stderr)
    except Exception as e:
        logging.warning("release notes not reported: %s", e)
    try:  # the share verdicts_cover_catalog judges, so a failing (or narrowly passing) build shows it
        if verdict_line := quality.verdict_coverage_message(db):
            print(f"verdicts: {verdict_line}", file=sys.stderr)
    except Exception as e:
        logging.warning("verdict coverage not reported: %s", e)
    # A release that couldn't be written in full is recorded as failed, so it is never served or a baseline.
    passed = quality.record_build(
        lake, db, run_date, DBT_TARGET / "manifest.json", results, passed, build_id, took, tuple(recorded),
        verdicts={
            "verdict_model": verdict.model(), "verdict_definition": verdict.DEFINITION_VERSION,
            "configured_image": verdict.image(), "rules_only_override": override, "verdicts_in_flight": in_flight,
        },
    )  # fmt: skip
    if draft:  # a draft writes no personal marts and is never served here: only Publish serves it
        print(
            f"draft {draft}: build {build_id} {'passed' if passed else 'failed'} its checks; recorded, not served"
        )
        return passed
    _write_personal_marts(lake, db, quality.SERVED_MARTS)
    if not passed:
        print(
            f"build {build_id} failed its checks: its release is recorded, the served release is unchanged "
            "(`coffeedata build-diff` shows what it would have changed)",
            file=sys.stderr,
        )
        return False
    # The release read above is the one this replaces: serve doesn't read it again (a 429 there would leave a
    # passing release recorded but unserved).
    quality.serve(lake, build_id, f"build for {run_date}", SERVED_DB, previous=served)
    print(f"built {db}; serving release {build_id}")
    return True


def cmd_publish_release(args: argparse.Namespace) -> None:
    """The publish job (the admin's Publish and Roll back): serve a recorded passing build, then upload the lake.
    publish: a draft, only while the served release is still the one it was built against (--baseline); rollback: an
    earlier release, never an unpublished draft. The site and the public export follow from the served release
    (site.yml), as after the weekly build. Re-serving the same build is idempotent, so a failed upload is retried by
    running this again."""
    from . import quality

    lake = Lake()
    now = (quality.served(lake) or {}).get("build_id")
    if args.action == "publish":
        if args.build not in quality.drafts(lake):
            raise SystemExit(f"publish-release: build {args.build} is not a draft build")
        if args.baseline != (now or "none") and args.build != now:
            raise SystemExit(f"publish-release: the served release is {now}, not the draft's baseline {args.baseline}: "
                             "build the draft again on it")  # fmt: skip
        if args.build != now:
            quality.serve(lake, args.build, args.reason, SERVED_DB, action="publish", previous=now)
    else:
        quality.rollback(lake, args.build, args.reason, SERVED_DB)
    cmd_publish(argparse.Namespace(message=f"{args.action} release {args.build}"))
    print(f"serving release {args.build}")


def cmd_decide(args: argparse.Namespace) -> None:
    """`decide export-labels`: a decisions snapshot (the admin's export) as candidate train labels (CLAUDE.md)."""
    from . import decisions

    doc = json.loads(Path(args.snapshot).read_text())
    decisions.check(doc)
    rows, skipped = decisions.export_labels(doc, decisions.held_out(Path(args.repo)))
    Path(args.out).write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    print(
        f"{len(rows)} candidate train labels written to {args.out}; {skipped} left out (held out, or no coffee_id)"
    )


def _write_personal_marts(lake: Lake, db: Path, catalog: tuple[str, ...]) -> None:
    """Shots and bags are personal, not part of a catalog release, so catalog checks don't hold them back: each is
    exported whenever its own model built."""
    import duckdb

    con = duckdb.connect(str(db), read_only=True)
    try:
        for m in (m for m in MARTS if m not in catalog):
            try:
                lake.write_mart(m, con, f"select * from {m}")
            except duckdb.Error as e:
                logging.warning("mart %s not exported: %s", m, e)
    finally:
        con.close()


def cmd_rollback(args: argparse.Namespace) -> None:
    """Serve an earlier passing release, then re-export the public tables and rebuild the site from it."""
    from . import quality, verdict

    lake = Lake()
    # A release whose verdicts weren't checked is served only with the flag and a reason, both logged, and only from
    # a local lake (verdict.refuse_on_remote).
    override = None
    if getattr(args, "allow_rules_only", False):
        if not args.reason:
            raise SystemExit("rollback --allow-rules-only needs --reason: the serving log records why")
        override = verdict.refuse_on_remote(f"rollback --allow-rules-only ({args.reason})", lake.url)
    to = quality.rollback(lake, args.to, args.reason, db=SERVED_DB, rules_only_override=override)
    cmd_publish(argparse.Namespace(message=f"rollback to release {to}"))
    _export_and_site(SERVED_DB, args.out)
    print(f"serving release {to}")


def _export_and_site(db: Path, out: str) -> None:
    """Everything customers see outside the dataset, from the served release."""
    cmd_export_public(argparse.Namespace(db=str(db), to="build/public"))
    if os.environ.get("PUBLIC_EXPORT_URL") and os.environ["PUBLIC_EXPORT_URL"] != "build/public":
        cmd_export_public(argparse.Namespace(db=str(db), to=os.environ["PUBLIC_EXPORT_URL"]))
    # Snowflake is loaded by its own workflow step after the site is built, so a Snowflake problem (such as a
    # contract change that needs `load-snowflake --migrate`) never holds back the site.
    cmd_site(argparse.Namespace(db=str(db), out=out, served=False))


def cmd_build_diff(args: argparse.Namespace) -> None:
    from . import quality

    _print(quality.build_diff(Lake(), args.old, args.new))


def cmd_build_hashes(args: argparse.Namespace) -> bool:
    """A build's recorded row count and content hash per release table; with --against, whether another build
    produced the same release; with --verify, whether its release files still hash to what it recorded. Exits 1 on
    any difference, so a verification can be scripted (docs/ingestion/RUNBOOK.md §5.6)."""
    from . import quality

    lake = Lake()
    hidden = quality.unpublished_drafts(lake)  # the default is never a draft no one published
    history = [b for b, _, _ in quality.builds(lake) if b not in hidden]
    build = args.build or (history[-1] if history else None)
    if not build:
        _print({"error": "no builds in this lake"})
        return False
    recorded = quality.build_hashes(lake, build)
    out: dict = {"build": build, "inputs": quality.build_inputs(lake, build), "method": quality.HASH_METHOD,
                 "excluded_columns": list(quality.PER_BUILD_COLUMNS)}  # fmt: skip
    out["tables"] = {t: {"rows": n, "hash": h, "method": m} for t, (n, h, m) in sorted(recorded.items())}
    same = bool(recorded)
    if not recorded:
        out["error"] = f"build {build} recorded no table hashes (it predates them, or isn't in this lake)"
    if args.against:
        diff = quality.compare_hashes(quality.build_hashes(lake, args.against), recorded)
        out["against"] = {
            "build": args.against,
            "same": all(d["same"] for d in diff.values()),
            "tables": diff,
        }
        same = same and out["against"]["same"]
    if args.verify:
        diff = quality.compare_hashes(recorded, quality.verify_release(lake, build))
        out["verify"] = {"same": all(d["same"] for d in diff.values()), "tables": diff}
        same = same and out["verify"]["same"]
    _print(out)
    return same


def cmd_override(args: argparse.Namespace) -> None:
    from . import quality

    path = quality.add_override(Lake(), args.roaster, args.run_date, args.action, args.reason, args.batch)
    print(
        f"recorded {args.action} for {args.roaster} {args.run_date} ({path.name}); the next build applies it"
    )


def cmd_publish(args: argparse.Namespace) -> None:
    lake = Lake()
    print(
        f"published {lake.publish(args.message)} files to {lake.url}"
        if lake.remote
        else "local lake; nothing to publish"
    )


def cmd_export_public(args: argparse.Namespace) -> None:
    from . import public

    _print(public.export(Path(args.db), args.to))


def cmd_load_snowflake(args: argparse.Namespace) -> None:
    from . import snowflake_load

    _print(
        snowflake_load.load(
            Path(args.source),
            migrate=getattr(args, "migrate", False),
            dry_run=getattr(args, "dry_run", False),
        )
    )


DISCOVER_TIMEOUT = timedelta(hours=4)  # the discover job's task timeout (src/terraform/ingestion.tf, 14400s)


def cmd_weekly(args: argparse.Namespace) -> None:
    """The whole weekly run, in order. Safe to re-run: each step skips what this run already has."""
    from . import verdict

    run = args.run_date
    rules_only = getattr(args, "allow_rules_only", False)
    # Before hours of crawling: the run's classify and build would fail without verdicts.
    verdict.require(rules_only)
    crawl_until = time.monotonic() + 60 * WEEKLY_CRAWL_MIN  # both ingest passes stop starting roasters here
    crawl_left = lambda: max(0.0, (crawl_until - time.monotonic()) / 60)  # noqa: E731
    if date.fromisoformat(run).day <= 7 or args.discover:
        lake = Lake()
        month = run[:7]
        done = {
            r[0]
            for r in lake.connect()
            .execute(
                f"select distinct split_part(source, '-', 1) from {lake.scan('registry')} "
                f"where strftime(added_at, '%Y-%m') = ?",
                [month],
            )
            .fetchall()
        }
        from . import control
        from .connectors import week_of
        from .lake import retry_transient

        # A source whose last discover this month ended `failed` (an Overpass outage still records what it answered)
        # or never ended (a killed attempt) is not done: re-running asks it again. Discover rows sit under their
        # week's Monday, so the month's start from the week of the 1st (the Cloud Run job's week, when it ran).
        first, last_week = week_of(f"{month}-01"), week_of(run)
        last = {
            r["connector"]: r
            for r in retry_transient(control.rows, lake)
            if r["job"] == "discover" and first <= r["run_date"].isoformat() <= last_week
        }

        def killed(r: dict) -> bool:
            """A `running` row older than the discover job's task timeout: that attempt died. A younger one may
            still be running (the Cloud Run job of the 1st), so it isn't started again alongside it."""
            started = r["started_at"] if r["started_at"].tzinfo else r["started_at"].replace(tzinfo=UTC)
            return control.now() - started > DISCOVER_TIMEOUT

        done -= {
            src
            for src, r in last.items()
            if r["status"] == "failed" or (r["status"] == "running" and killed(r))
        }
        for src in DISCOVER_SOURCES:
            if src in done and not args.discover:
                continue  # once a month; re-running the week doesn't re-record it
            try:
                discover_source(lake, src, week=week_of(run))
            except Exception as e:  # noqa: BLE001 - discovery is best-effort; the catalog run must still happen
                logging.warning("discover %s failed: %s", src, e)
    # Publish after every step that records new data, so a later failure (build, export, Snowflake, site) or a
    # job timeout never loses what was already fetched or paid for. Re-running the week resumes from the lake.
    cmd_probe(argparse.Namespace(stale_days=28, only=None, sample=args.sample, workers=16, run_date=run))
    cmd_publish(argparse.Namespace(message=f"weekly run {run}: discover and probe"))
    cmd_ingest(
        argparse.Namespace(
            run_date=run,
            only=None,
            sample=args.sample,
            retry_failed=False,
            workers=32,
            shopify_rps=SHOPIFY_RPS,
            deadline_min=crawl_left(),
        )
    )
    cmd_publish(argparse.Namespace(message=f"weekly run {run}: catalogs"))
    cmd_ingest(
        argparse.Namespace(
            run_date=run,
            only=None,
            sample=None,
            retry_failed=True,
            workers=16,
            shopify_rps=SHOPIFY_RPS,
            deadline_min=crawl_left(),
        )
    )
    cmd_publish(argparse.Namespace(message=f"weekly run {run}: retries"))
    cmd_enrich(argparse.Namespace(limit=args.enrich_limit, run_date=run))
    cmd_publish(argparse.Namespace(message=f"weekly run {run}: enrichment"))
    classify_failed = None
    try:  # as in the build job: a failed classify fails the run, but the build still runs on the stored verdicts
        cmd_classify(argparse.Namespace(limit=100_000, run_date=run, wait=45, allow_rules_only=rules_only))
    except SystemExit as e:
        classify_failed = str(e.code)
        print(f"classify failed: {classify_failed}", file=sys.stderr)
    cmd_publish(argparse.Namespace(message=f"weekly run {run}: verdicts"))
    # The checks gate publishing, not the run: the build is recorded and published either way (its results and a
    # copy of its catalog marts), but only a passing build replaces the current marts, public tables and site.
    accept = getattr(args, "accept_volume_change", False)
    passed = (
        cmd_build(
            argparse.Namespace(
                db=args.db, run_date=run, accept_volume_change=accept, allow_rules_only=rules_only
            )
        )
        is not False
    )
    cmd_publish(
        argparse.Namespace(message=f"weekly run {run}: {'marts' if passed else 'failed build record'}")
    )
    if not passed:
        raise SystemExit(f"weekly run {run}: the build failed its data checks; nothing derived was published")
    # Facts-only tables and the site come from the served release (this build's, since it passed).
    _export_and_site(SERVED_DB, args.out)
    if classify_failed:
        raise SystemExit(f"weekly run {run}: classify failed; the build ran on the verdicts already stored")


def cmd_shot(args: argparse.Namespace) -> None:
    from . import shots

    lake = Lake()
    if args.action == "add":
        shot, matches = shots.log_shot(json.loads(args.json), lake)
    else:
        body = Path(args.file).read_text() if args.file else sys.stdin.read()
        shot, matches = shots.log_shot(shots.parse_issue_body(body) | {"source": "issue"}, lake)
    lake.publish(f"shot {shot.shot_id}")
    print(shots.issue_reply(shot, matches, lake))


def cmd_add_roaster(args: argparse.Namespace) -> None:
    from . import issueform

    if args.list:
        return _add_roasters(Path(args.list).read_text("utf-8-sig"), args.dry_run)
    if args.dry_run:
        raise SystemExit("--dry-run needs --list")
    body = Path(args.file).read_text() if args.file else sys.stdin.read()
    fields = issueform.parse(body)
    if "roasters" in fields:  # the "Add several roasters" form
        if len(fields) > 1:  # a "### " line in the list would start a section, and drop the lines after it
            raise SystemExit("nothing was added: the list has a heading in it")
        return _add_roasters(fields["roasters"])
    _add_roaster(fields)


def _add_roaster(fields: dict[str, str]) -> None:
    """Add or opt out one roaster, from the "Add a roaster" form's fields."""
    from . import discover, issueform, roaster_list

    try:
        domain = roaster_list.domain_of(fields.get("website", ""))
        state = discover.state_code(fields.get("state", ""))
    except ValueError as e:
        raise SystemExit(str(e)) from None
    opted_out = issueform.checked(fields.get("opt out", ""))
    lake = Lake()
    if not opted_out and roaster_list.known(lake).has_opted_out(domain):
        raise SystemExit(f"{domain} is opted out: it isn't added, and its site isn't fetched")
    _record_roasters(lake, [roaster_list.Entry(domain, fields.get("name") or domain, state)], opted_out)
    if opted_out:
        lake.publish(f"opt out {domain}")
        print(f"`{domain}` is opted out and won't be fetched again.")
        return
    rows = discover.probe([domain], workers=1)
    lake.write_partition("probes", _today(), new_batch_id(), rows)
    lake.publish(f"add roaster {domain}")
    p = rows[0]
    print(
        f"Recorded **{fields.get('name') or domain}** (`{domain}`). Probe: `{p['status']}`, platform "
        f"`{p['platform'] or 'unknown'}`. Its catalog is fetched in the next weekly run."
    )


def _add_roasters(text: str, dry_run: bool = False) -> None:
    """Add every roaster on the list (roaster_list.parse), and print what happened to each. A line
    that can't be used stops it before anything is written. A roaster to skip is never fetched, but one in the
    registry whose shop no probe has found is asked again (roaster_list.skipped)."""
    from . import discover, roaster_list

    try:
        entries = roaster_list.parse(text)
    except roaster_list.ListError as e:
        raise SystemExit(f"nothing was added: {e}") from None
    lake = Lake()
    try:
        why, again = roaster_list.skipped(lake, [e.roaster_id for e in entries])
    except RuntimeError as e:
        raise SystemExit(f"nothing was added: {e}") from None
    new = [e for e in entries if e.roaster_id not in why]
    if dry_run:
        print(roaster_list.report(entries, why, again, None))
        return
    if new:
        _record_roasters(lake, new)
    # Published before any site is asked, so a run that stops while probing has still added them; and even with
    # nothing new, so a run after a failed upload sends what that one left staged.
    lake.publish(f"add {len(new)} roasters")
    ask = [e.roaster_id for e in new] + again
    rows = discover.probe(ask, deadline_s=roaster_list.PROBE_BUDGET_S, paced=True) if ask else []
    # Only the shops found are recorded. Any other row would count as asked, and put the roaster's next probe off by
    # weeks (probe_todo); without one, the next weekly probe asks a new roaster, from another address than the form's.
    found = [r for r in rows if r["status"] == "ok"]
    if lake.write_partition("probes", _today(), new_batch_id(), found):
        lake.publish(f"probe {len(found)} listed roasters")
    print(roaster_list.report(entries, why, again, {r["roaster_id"]: r for r in rows}))


def _record_roasters(lake: Lake, entries: list[roaster_list.Entry], opted_out: bool = False) -> None:
    """One registry file for these roasters, named after the roaster when there is one."""
    now = datetime.now(UTC).replace(microsecond=0)
    name = entries[0].roaster_id if len(entries) == 1 else "list"
    lake.write(
        "registry",
        f"registry/source=manual/{name}-{new_batch_id()}.parquet",
        [
            {
                "added_at": now,
                "source": "manual",
                "roaster_id": e.roaster_id,
                "name": e.name,
                "city": e.city or None,
                "state": e.state,
                "tagged_roastery": True,
                "opted_out": opted_out,
            }
            for e in entries
        ],
    )


def cmd_site(args: argparse.Namespace) -> None:
    from . import site

    # The release customers get now, read from the lake; nothing is written to it.
    if args.served:
        from . import quality

        release = quality.served(Lake())
        if release is None and args.skip_if_unserved:
            print("nothing is served yet: the site isn't built", file=sys.stderr)
            return
        if release is None:
            raise SystemExit(
                "nothing is served yet: the site is built from the served release, which the first weekly run "
                "whose checks pass creates (or `coffeedata rollback --to <build>`)"
            )
        # A release served without checked verdicts (an outdated image's build served itself) isn't rendered.
        try:
            quality.servable(Lake(), release["build_id"])
        except ValueError as e:
            raise SystemExit(f"the served release isn't rendered: {e}") from None
        quality.materialize(Lake(), release["build_id"], Path(args.db))
    print(site.build(Path(args.db), Path(args.out)))


def cmd_heal(args: argparse.Namespace) -> None:
    from .heal.cli import main as heal_main

    sys.exit(heal_main(args.rest))


def cmd_mcp(args: argparse.Namespace) -> None:
    from .mcp_server import mcp

    mcp.run()


def cmd_delete_user(args: argparse.Namespace) -> None:
    from . import erase

    main, photos, users = Lake(), Lake.photos(), Lake.users()
    try:
        p = erase.plan(args.username, main, photos, users, force=args.force, only_recs=args.only_recs)
    except erase.EraseError as e:
        sys.exit(str(e))
    print(f"{p.username} ({p.user_id}):")
    for url, paths in p.files.items():
        print(f"  {url}: {len(paths)} files")
        for rel in paths:
            print(f"    {rel}")
    for m in p.marts:
        print(f"  marts/{m}.parquet: rewritten without their rows")
    for src in p.absent:
        print(f"  {src}: no files there yet, nothing to delete")
    if args.dry_run:
        print("Dry run: nothing deleted.")
        return
    if args.only_recs:
        print(f"Recording the erasure, then waiting {erase.SETTLE:.0f} s for uploads already under way.")
        done = erase.erase_recs(p, main, photos, users)
        n = sum(len(v) for v in done.files.values())
        print(
            f"Deleted {n} files. The app refuses their old ratings and answers from now on; nothing to redeploy."
        )
        return
    erase.apply(p, main, photos, users)
    print("Deleted. Deploy again (or restart the service) so the app forgets the turned-off account.")


def cmd_importer_snapshot(args: argparse.Namespace) -> bool:
    """This week's private snapshot of each importer's public offer list (importers.py). Exits 1 if any failed."""
    from . import importers
    from .http import PoliteClient

    if unknown := set(args.importer or ()) - set(importers.IMPORTERS):
        raise SystemExit(
            f"no importer {', '.join(sorted(unknown))}; known: {', '.join(sorted(importers.IMPORTERS))}"
        )
    if args.accept_drop and (scheduled := set(args.importer or ()) & set(importers.SCHEDULE_ONLY)):
        raise SystemExit(
            f"{', '.join(sorted(scheduled))} is fetched only by the scheduled run; a drop there can't be accepted"
            " on a dispatch"
        )
    if args.accept_drop and len(set(args.importer or ())) != 1:
        raise SystemExit(
            "--accept-drop needs exactly one --importer: the override covers the importer checked by hand"
        )
    lake = Lake.importers()
    if args.require_hub and not lake.remote:
        # a local lake on a CI runner is thrown away with it: the run would report "stored" and keep nothing
        raise SystemExit(f"COFFEEDATA_IMPORTERS must be an hf://datasets/ URL here, not {lake.url!r}")
    # One page per host for the HTML importers; Royal's listing pages wait ROYAL_PAGE_INTERVAL (importers.read_royal)
    # on top of the client's spacing. A slow page gets a minute. This is the one client allowed to reach a host only
    # the scheduled importers job fetches (http.schedule_only_host); importers.royal_listing_url decides whether it does.
    # The run stops at IMPORTERS_DEADLINE_S, a little under the workflow's job timeout, so a long Royal pass ends as a
    # recorded failure (DeadlineReached) instead of a killed job.
    with PoliteClient(
        timeout=60.0,
        retries=3,
        schedule_only_ok=True,
        deadline_s=importers.IMPORTERS_DEADLINE_S,
        redact_hosts=True,  # its log is public: no line names a host or URL (Royal's address)
    ) as client:
        results = importers.snapshot(lake, client, args.importer, accept_drop=args.accept_drop)
    _print(results)
    if args.results:
        args.results.parent.mkdir(parents=True, exist_ok=True)
        args.results.write_text(json.dumps(importers.public_results(results), indent=1) + "\n")
    return all(r["status"] != "failed" for r in results)


def cmd_importer_build(args: argparse.Namespace) -> bool:
    """The importers' derived view: the private dbt project (dbt_importers/) over $COFFEEDATA_IMPORTERS, read only,
    into its own database file, build/importers.duckdb (importers.DB, the only place it builds). Exits 1 if a model or
    check failed.

    With --log-file, dbt's output goes to that file and only counts are printed (importers.run_counts): what the
    workflow does, since its log is public and a failing query's error can quote a lot's value. With --publish, a
    build that passed is sent to the private dataset (importers.publish_derived, counts printed); a failed build
    sends nothing, so the copy there stays the last good one."""
    import tempfile

    from . import importers

    lake = Lake.importers()
    if args.publish and not lake.remote:
        raise SystemExit(
            f"--publish needs COFFEEDATA_IMPORTERS to be an hf://datasets/ URL, not {lake.url!r}"
        )
    if args.log_file is None:
        ok = importers.build(lake)
        counts = None
    else:
        with tempfile.TemporaryDirectory() as target:
            ok = importers.build(lake, target=Path(target), log=args.log_file)
            counts = importers.run_counts(Path(target))
    summary: dict = {"build": "passed" if ok else "failed"}
    if counts is not None:
        summary["dbt"] = counts
    _print(summary)
    if ok and args.publish:
        _print({"published": importers.publish_derived(lake, sha=os.environ.get("GITHUB_SHA"))})
    return ok


def cmd_usage_build(args: argparse.Namespace) -> bool:
    """The usage reports: the private dbt project (dbt_usage/) over $COFFEEDATA_USAGE, read only, into its own
    database, build/usage.duckdb, after checking the geo files config/geo.lock pins. Exits 1 if a model or check
    failed (the search-text detector included). Prints counts only: dbt's output goes to --log-file (default
    build/usage-dbt.log, never the console), since a failing query's error could quote a search. With --alerts-out,
    writes the triage alerts for `python -m coffeedata.triage usage`: whether the dataset holds recent events
    (usage_build.events_alert, from file names), whether the reports were built and passed their checks (build_alert, with
    the reason), and, when it ran, the detector's (counts and pattern names, never text). A dataset with no event at all is
    reported and not built: there is nothing to build from. One that can't be listed writes no alerts and exits 1,
    saying why."""
    import tempfile

    from . import geo, usage_build

    try:
        stored = usage_build.events_state()
    except usage_build.NotListed as e:
        raise SystemExit(f"usage-build: the usage dataset's files couldn't be listed: {e}") from None
    events = usage_build.events_alert(stored, _today())

    def write_alerts(*alerts: dict) -> None:
        if args.alerts_out:
            args.alerts_out.write_text(json.dumps([events, *alerts], indent=1))

    if stored["newest"] is None:
        write_alerts()
        _print({"build": "not attempted: no event is stored", "events": events["summary"]})
        return True  # nothing failed here; the alert carries it
    # what a build killed part-way leaves behind
    write_alerts(usage_build.build_alert({usage_build.BUILT: usage_build.UNFINISHED}))
    catalog = None
    if args.catalog:
        catalog = {t: str((args.catalog / f"{t}.parquet").resolve()) for t in ("dim_roaster", "dim_coffee")}
    with tempfile.TemporaryDirectory() as target:
        try:
            ok = usage_build.build(catalog=catalog, today=_today(), target=Path(target), log=args.log_file)
        except Exception as e:
            reason = usage_build.build_failure(e)
            write_alerts(usage_build.build_alert({usage_build.BUILT: reason}))
            if isinstance(e, geo.GeoFileError):
                raise SystemExit(f"usage-build: {reason}") from None
            raise
        counts = usage_build.run_counts(Path(target))
        outcome, detector = usage_build.judge(ok, usage_build.ROOT / usage_build.DB, Path(target))
    write_alerts(outcome, *([detector] if detector else []))
    _print({
        "build": "passed" if ok else "failed", "dbt": counts,
        "reports": outcome["summary"] or "built",
        "detector": detector["summary"] if detector else "not run",
        "events": events["summary"] or f"newest stored day {stored['newest']}",
    })  # fmt: skip
    return ok


def cmd_geo_update(args: argparse.Namespace) -> None:
    """Prepare a new pinned geo database (geo.py) from DB-IP's and GeoNames' downloads, measure what masking costs on
    it, and print the lock entries; --write-lock replaces config/geo.lock (a reviewed PR's change). The usage-geo
    workflow runs this and uploads the two files (geo-publish) before a PR pins them. With --old-geo, prints how many
    stored events would change city."""
    from . import geo

    out = args.out
    dbip = f"geo/dbip-city-lite-{args.dbip_release[:7]}.parquet"
    cities = f"geo/geonames-{args.cities_release}.parquet"
    measured = geo.prepare_dbip(args.dbip, out / dbip)
    named = geo.prepare_cities(args.cities, args.admin1, out / cities)
    entries = {
        geo.DBIP: {"file": dbip, "release": args.dbip_release, "sha256": geo.sha256(out / dbip),
                   "source": args.dbip_url or geo.DBIP_URL.format(month=args.dbip_release[:7]),
                   "source_sha256": geo.sha256(args.dbip), "licence": "CC BY 4.0",
                   "attribution": "IP Geolocation by DB-IP (https://db-ip.com)"},
        geo.CITIES: {"file": cities, "release": args.cities_release, "sha256": geo.sha256(out / cities),
                     "source": geo.CITIES_URL, "source_sha256": geo.sha256(args.cities),
                     "admin1_source": geo.ADMIN1_URL, "admin1_sha256": geo.sha256(args.admin1),
                     "licence": "CC BY 4.0", "attribution": "City populations by GeoNames (https://www.geonames.org)"},
    }  # fmt: skip
    _print({"dbip": measured, "cities": named})
    if args.old_geo:
        from .usage_build import dataset, sources

        _print({"events_changing_city": geo.changed_events(sources(dataset()), args.old_geo, out / dbip)})
    text = geo.render_lock(entries)
    print(text)
    if args.write_lock:
        geo.LOCK.write_text(text)


def cmd_geo_publish(args: argparse.Namespace) -> None:
    """Upload the two files geo-update prepared to the usage dataset ($COFFEEDATA_USAGE), adding only (geo.publish).
    For the usage-geo workflow; the lock that pins them is a PR of its own, after this."""
    from . import geo
    from .usage_build import dataset

    root = dataset()
    if not root.startswith("hf://datasets/"):
        raise SystemExit("geo-publish: COFFEEDATA_USAGE must be an hf://datasets/ address")
    _print(geo.publish(root.removeprefix("hf://datasets/").strip("/"), args.out))


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["heal"]:  # its own parser, so `coffeedata heal --help` is heal's help
        cmd_heal(argparse.Namespace(rest=argv[1:]))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    p = argparse.ArgumentParser(prog="coffeedata", description="Lake: $COFFEEDATA_LAKE (default ./lake)")
    sub = p.add_subparsers(required=True)

    def add(name: str, fn, help_: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        return sp

    ini = add("init", cmd_init, "create the lake (for hf://: the dataset repo, card and table schemas)")
    ini.add_argument("--public", action="store_true", help="make a new HF dataset public (default private)")
    d = add("discover", cmd_discover, "record roasters from open datasets (each source on its own)")
    d.add_argument("source", nargs="+", choices=DISCOVER_SOURCES, help="one or more, run in the order given")
    d.add_argument("--release", help="Overture release (default: latest)")
    d.add_argument("--states", nargs="*", help="OSM: limit to these state codes")
    d.add_argument(
        "--publish",
        action="store_true",
        help="publish to the remote lake after each source (the Cloud Run job)",
    )

    pr = add("probe", cmd_probe, "detect storefront platforms for roasters not probed recently")
    pr.add_argument("--stale-days", type=int, default=28)
    pr.add_argument(
        "--unreachable-days",
        type=int,
        default=7,
        help="re-probe an unreachable roaster this many days after its last ok probe, doubling per failed probe "
        "(at most --stale-days)",
    )
    pr.add_argument("--only", help="probe these roaster_ids (domains, comma-separated), registry or not")
    pr.add_argument("--sample", type=int)
    pr.add_argument("--workers", type=int, default=16)
    pr.add_argument("--run-date", type=_run_date, default=_today())
    pr.add_argument(
        "--deadline-min",
        type=_positive_float,
        help="start no roaster after this many minutes; the rest wait for the next run",
    )

    sc = add(
        "screen",
        cmd_screen,
        "record what one state's discovery candidates' sites say (robots.txt, home page, first product page); "
        "decides nothing",
    )
    sc.add_argument("--state", required=True, help="the US state to screen (two letters), one per run")
    sc.add_argument("--max-places", type=int, default=3000, help="at most this many places in the run")
    sc.add_argument("--workers", type=int, default=16)
    sc.add_argument("--run-date", type=_run_date, default=_today())
    sc.add_argument("--deadline-min", type=_positive_float, default=90.0,
                    help="start no place after this many minutes; the rest wait for the next run")  # fmt: skip
    sc.add_argument("--dry-run", action="store_true", help="list how many places are due and request nothing")

    sv = add(
        "screen-verdicts",
        cmd_screen_verdicts,
        "Claude's decisions on the places the roaster screen's rules left undecided (collects finished batches first)",
    )
    sv.add_argument("--run-date", type=_run_date, default=_today())
    sv.add_argument("--cap", type=int, default=None,
                    help="at most this many places sent this ISO week (default: COFFEEDATA_SCREEN_VERDICT_WEEKLY_CAP, "
                    "else 1,000)")  # fmt: skip
    sv.add_argument("--dry-run", action="store_true", help="count what is pending and send nothing")

    pu = add(
        "pull", cmd_pull, "probe places, then a counted crawl of each storefront found (the admin's Pull now)"
    )
    pu.add_argument("--only", required=True, help="the places: domains, comma-separated")
    pu.add_argument("--run-date", type=_run_date, default=_today(), help="any day of the week to crawl into")

    i = add("ingest", cmd_ingest, "fetch catalogs for this run (skips roasters already fetched in it)")
    i.add_argument("--run-date", type=_run_date, default=_today())
    i.add_argument("--only", help="one roaster_id (domain)")
    i.add_argument("--sample", type=int)
    i.add_argument("--retry-failed", action="store_true", help="only roasters whose fetch failed in this run")
    i.add_argument("--workers", type=int, default=32)
    i.add_argument(
        "--deadline-min", type=_positive_float, help="stop starting roasters after this many minutes"
    )
    i.add_argument(
        "--shopify-rps",
        type=_positive_float,
        default=SHOPIFY_RPS,
        help="requests/s across all Shopify stores together (default %(default)s; halves itself on 429s)",
    )

    from .connectors import CONNECTORS

    cr = add("crawl", cmd_crawl, "one connector's weekly job (or its resume) into its raw partition")
    cr.add_argument("--connector", required=True, choices=sorted(CONNECTORS))
    cr.add_argument("--run-date", type=_run_date, default=_today(), help="any day of the week to crawl")
    cr.add_argument(
        "--deadline-min", type=_positive_float, help="stop starting roasters after this many minutes"
    )
    cr.add_argument("--rps", type=_positive_float, help="override the connector's request budget (req/s)")
    cr.add_argument("--slice", help="crawl one slice k/n of a salted-hash split of its roasters, e.g. 0/3")
    cr.add_argument("--salt", default="arm", help="the split's salt (record it with the results)")
    cr.add_argument(
        "--only",
        help="fetch this roaster_id (or several, comma-separated), even if done or quarantined this week "
        "(RUNBOOK section 7); a place of the source list the owner flagged is fetched before it's in a published registry",
    )
    cr.add_argument("--test", type=_test_id, help=TEST_HELP)
    mg = add("merge", cmd_merge, "union the week's connector partitions into the run dbt reads")
    mg.add_argument("--run-date", type=_run_date, default=_today(), help="any day of the week to merge")
    rr = add("crawl-retry", cmd_crawl_retry, "resume the run's parked stores from their blocked page")
    rr.add_argument("--run-date", type=_run_date, default=_today())
    rr.add_argument("--workers", type=int, default=8)
    rr.add_argument("--connector", choices=sorted(CONNECTORS), help="design B: that connector's partition")
    rr.add_argument(
        "--deadline-min",
        type=_positive_float,
        help=f"stop starting stores after this many minutes (default: the connector's, else {CRAWL_RETRY_MIN:.0f})",
    )
    rr.add_argument("--test", type=_test_id, help=TEST_HELP + " (needs --connector)")

    dq = add(
        "fetch-health",
        cmd_fetch_health,
        "fetch-health check: did each fetch return a catalog of about the right size (gate rules, unmerged week)",
    )
    dq.add_argument("--run-date", type=_run_date, default=_today(), help="any day of the week to check")
    dq.add_argument(
        "--force", action="store_true", help="check now, even while a crawl runs or nothing new has landed"
    )

    ew = add(
        "enrich-week", cmd_enrich_week, "post-load enrichment: Claude candidates from raw, after the merge"
    )
    ew.add_argument("--run-date", type=_run_date, default=_today())
    ew.add_argument("--limit", type=int, default=2000)
    ew.add_argument("--submit", action="store_true", help="send to Claude (spends); without it, only count")
    add(
        "egress-check",
        cmd_egress_check,
        "flag egress IPs refused on >8%% of first contacts two runs in a row",
    )

    c = add("classify", cmd_classify, "Claude's coffee-or-not verdicts (collects finished batches first)")
    c.add_argument("--limit", type=int, default=100_000)
    c.add_argument("--run-date", default=None)
    c.add_argument("--wait", type=int, default=0, help="minutes to wait for the new batch")
    c.add_argument(
        "--prefilter-build",
        help="a draft's build: classify only what its census lists as taken out by a new keyword filter with no "
        "verdict (the admin's Classify these)",
    )
    c.add_argument(
        "--allow-rules-only",
        action="store_true",
        help="exit 0 without a verdict model or credentials (local and dev runs; also COFFEEDATA_ALLOW_RULES_ONLY=1)",
    )
    ev = add("eval-classifier", cmd_eval_classifier, "score a verdict model on the labeled sets")
    ev.add_argument("--model", required=True)
    ev.add_argument("--labels", default="tests/fixtures/classifier_labels.jsonl")
    ev.add_argument("--sets", default="train,validation")
    ev.add_argument("--predict", help="JSON list of products to predict (a sealed set); writes --out")
    ev.add_argument("--out", default="predictions.json")
    e = add("enrich", cmd_enrich, "Claude enrichment of pending coffees (collects finished batches first)")
    e.add_argument("--limit", type=int, default=2000)
    e.add_argument("--run-date", type=_run_date, default=_today())

    b = add("build", cmd_build, "dbt build from the lake, then export marts")
    b.add_argument("--db", default="build/coffee.duckdb")
    b.add_argument(
        "--run-date",
        type=_run_date,
        help="the run this build checks (default: the latest in the lake). A run older than the latest in the "
        "lake fails public_coffee_is_fresh, so this can't re-release an earlier week: to serve one again, "
        "`coffeedata rollback` to its release, or build the latest week",
    )
    b.add_argument(
        "--accept-volume-change",
        action="store_true",
        help="let one build through the volume check and the anomaly bands (it becomes the next baseline, and "
        "the bands' history starts again at it); the fixed floors still apply",
    )
    b.add_argument(
        "--allow-rules-only",
        action="store_true",
        help="turn off the verdict gate (verdicts_cover_catalog) for a deliberate rules-only build (local and dev "
        "runs; also COFFEEDATA_ALLOW_RULES_ONLY=1)",
    )

    b.add_argument(
        "--draft", type=_draft_id, help="a draft build (the admin's): recorded with this id, never served"
    )
    b.add_argument("--snapshot", help="the decisions snapshot to apply (its id in COFFEEDATA_SNAPSHOTS)")
    b.add_argument("--snapshot-sha256", help="the snapshot's digest, as the admin recorded it")

    pr2 = add(
        "publish-release", cmd_publish_release, "serve a draft (publish) or an earlier release (rollback)"
    )
    pr2.add_argument("--build", required=True)
    pr2.add_argument("--action", choices=["publish", "rollback"], required=True)
    pr2.add_argument(
        "--baseline", help="publish: the served build the draft was built against ('none': nothing)"
    )
    pr2.add_argument("--reason", required=True)

    dc = add(
        "decide", cmd_decide, "the owner's decisions: export-labels (candidate train labels from a snapshot)"
    )
    dc.add_argument("what", choices=["export-labels"])
    dc.add_argument("--snapshot", required=True, help="a decisions snapshot JSON (the admin's export)")
    dc.add_argument("--out", default="build/owner_labels.jsonl")
    dc.add_argument("--repo", default=".", help="the checkout with eval/sealed and tests/fixtures (held out)")

    bd = add(
        "build-diff", cmd_build_diff, "what changed between two builds (default: the last two that passed)"
    )
    bd.add_argument("--old")
    bd.add_argument("--new")

    bh = add(
        "build-hashes",
        cmd_build_hashes,
        "a build's row count and content hash per release table (default: the latest build), and whether another "
        "build's match; exits 1 on a difference",
    )
    bh.add_argument("build", nargs="?", help="build id (default: the latest build in the lake)")
    bh.add_argument(
        "--against", help="another build id: compare its hashes with this build's, table by table"
    )
    bh.add_argument(
        "--verify", action="store_true", help="re-hash this build's release files and compare with its record"
    )

    rb = add(
        "rollback", cmd_rollback, "serve an earlier passing release (default: the one before the current)"
    )
    rb.add_argument(
        "--to", help="build id of the release to serve, or 'served' to re-export the served one (no crawl)"
    )
    rb.add_argument("--reason", default="", help="recorded in marts/release.parquet")
    rb.add_argument(
        "--allow-rules-only",
        action="store_true",
        help="serve a release whose Claude verdicts weren't checked (no verdict model, or verdicts_cover_catalog "
        "didn't run); needs --reason, and the serving log records it",
    )
    rb.add_argument("--out", default="build/site")

    ov = add("override", cmd_override, "accept, reject or pin one roaster-week's fetch for the history")
    ov.add_argument("--roaster", required=True)
    ov.add_argument("--run-date", type=_run_date, required=True)
    ov.add_argument("--action", choices=["accept", "reject", "use_batch"], required=True)
    ov.add_argument("--batch", help="the batch to count (use_batch)")
    ov.add_argument("--reason", required=True)

    pb = add("publish", cmd_publish, "upload staged lake files to the remote lake")
    pb.add_argument("--message", default=f"publish {_today()}")

    ep = add(
        "export-public", cmd_export_public, "export the facts-only public tables (dir, hf://, s3://, gs://)"
    )
    ep.add_argument(
        "--db", default=str(SERVED_DB), help="default: the served release, never an unchecked build"
    )
    ep.add_argument("--to", default=os.environ.get("PUBLIC_EXPORT_URL", "build/public"))

    sf = add(
        "load-snowflake", cmd_load_snowflake, "load an export-public folder into Snowflake (internal stage)"
    )
    sf.add_argument("--from", dest="source", default="build/public")
    sf.add_argument(
        "--migrate",
        action="store_true",
        help="after a public contract change: recreate changed tables and their share views, then load",
    )
    sf.add_argument(
        "--dry-run",
        action="store_true",
        help="change nothing: print the checks' reads and the statements it would run",
    )

    w = add("weekly", cmd_weekly, "the full weekly run")
    w.add_argument("--run-date", type=_run_date, default=_today())
    w.add_argument("--sample", type=int, help="only N roasters (for trying it out)")
    w.add_argument("--discover", action="store_true", help="run discovery even if it isn't the first week")
    w.add_argument("--enrich-limit", type=int, default=2000)
    w.add_argument("--db", default="build/coffee.duckdb")
    w.add_argument("--out", default="build/site")
    w.add_argument("--accept-volume-change", action="store_true", help="see build --accept-volume-change")
    w.add_argument(
        "--allow-rules-only", action="store_true", help="see classify and build --allow-rules-only"
    )

    s = add("shot", cmd_shot, "log a shot")
    s.add_argument("action", choices=["add", "from-issue"])
    s.add_argument("--json", help="shot fields as JSON (add)")
    s.add_argument("--file", help="issue body file (from-issue); default stdin")

    du = add(
        "delete-user",
        cmd_delete_user,
        "delete one person's shots, bags, gear, ratings, answers to their picks, photos and account",
    )
    du.add_argument("username")
    du.add_argument("--dry-run", action="store_true", help="list the files, delete nothing")
    du.add_argument(
        "--force", action="store_true", help="even if the account isn't turned off (the app isn't running)"
    )
    du.add_argument(
        "--only-recs",
        action="store_true",
        help="only their 'Your next bag' ratings and answers; the account stays on and signed in",
    )

    ar = add("add-roaster", cmd_add_roaster, "add (or opt out) a roaster from an issue-form body")
    ar.add_argument("--file", help="issue body file; default stdin")
    ar.add_argument(
        "--list",
        help="add many: a file with one roaster a line, `website, name, state, city` (city optional)",
    )
    ar.add_argument(
        "--dry-run", action="store_true", help="with --list: say what would be added, write and fetch nothing"
    )

    st = add("site", cmd_site, "build the static site")
    st.add_argument(
        "--db", default=str(SERVED_DB), help="default: the served release, never an unchecked build"
    )
    st.add_argument("--out", default="build/site")
    st.add_argument(
        "--served",
        action="store_true",
        help="first fetch the served release from the lake into --db (read-only)",
    )
    st.add_argument(
        "--skip-if-unserved",
        action="store_true",
        help="with --served: build nothing and exit 0 when no release is served yet (the site workflow)",
    )

    imp = add(
        "importer-snapshot",
        cmd_importer_snapshot,
        "this week's private snapshot of green importers' public offer lists ($COFFEEDATA_IMPORTERS)",
    )
    imp.add_argument(
        "--importer",
        action="append",
        help="only this importer (repeatable): cafe_imports, interamerican, royal_coffee (scheduled runs only)",
    )
    imp.add_argument(
        "--accept-drop",
        action="store_true",
        help="with one --importer: store its week even with under half the lots of its last stored week (a real "
        "drop, checked by hand)",
    )
    imp.add_argument(
        "--require-hub", action="store_true", help="fail unless COFFEEDATA_IMPORTERS is an hf:// dataset (CI)"
    )
    imp.add_argument(
        "--results",
        type=Path,
        help="also write each importer's key, week, status, and a failed fetch's HTTP status and phase to this JSON "
        "file (importers.public_results: no error text, no URL), for importers-alerts",
    )

    ib = add(
        "importer-build",
        cmd_importer_build,
        "derive importer offers (private dbt project) from $COFFEEDATA_IMPORTERS into their own private database",
    )
    ib.add_argument(
        "--log-file",
        type=Path,
        help="write dbt's output to this file and print only counts (CI: its log is public)",
    )
    ib.add_argument(
        "--publish",
        action="store_true",
        help="after a build that passed, send importer_offers to the private dataset's derived/ (replaced each "
        "build; needs an hf:// COFFEEDATA_IMPORTERS)",
    )

    ub = add(
        "usage-build",
        cmd_usage_build,
        "derive the usage reports (private dbt project) from $COFFEEDATA_USAGE into their own private database",
    )
    ub.add_argument(
        "--log-file",
        type=Path,
        help="where dbt's output goes (default build/usage-dbt.log; never the console)",
    )
    ub.add_argument(
        "--catalog", type=Path, help="a folder with the served release's dim_roaster/dim_coffee.parquet"
    )
    ub.add_argument(
        "--alerts-out", type=Path, help="write the triage alerts JSON here (stored events, the detector)"
    )
    gu = add("geo-update", cmd_geo_update, "prepare a new pinned IP-to-city database and its lock entries")
    gu.add_argument("--dbip", type=Path, required=True, help="DB-IP IP to City Lite CSV download (.csv.gz)")
    gu.add_argument("--dbip-release", required=True, help="its release date, YYYY-MM-DD")
    gu.add_argument("--dbip-url", help="where it was downloaded (default: DB-IP's free URL for that month)")
    gu.add_argument("--cities", type=Path, required=True, help="GeoNames cities500.zip")
    gu.add_argument("--admin1", type=Path, required=True, help="GeoNames admin1CodesASCII.txt")
    gu.add_argument("--cities-release", required=True, help="the GeoNames download's date, YYYY-MM-DD")
    gu.add_argument("--out", type=Path, default=Path("build/geo-update"))
    gu.add_argument(
        "--old-geo", type=Path, help="the locked DB-IP parquet, to count events whose city would change"
    )
    gu.add_argument("--write-lock", action="store_true", help="replace config/geo.lock")
    gp = add("geo-publish", cmd_geo_publish, "upload geo-update's two files to the usage dataset (add only)")
    gp.add_argument("--out", type=Path, default=Path("build/geo-update"), help="geo-update's --out folder")

    add("mcp", cmd_mcp, "run the MCP server over stdio")
    heal = add(
        "heal", cmd_heal, "self-healing: failures -> incidents -> sandboxed, gated fixes (docs/HEAL.md)"
    )
    heal.add_argument(
        "rest", nargs=argparse.REMAINDER, help="watch, investigate, incidents, ... (heal --help)"
    )

    args = p.parse_args(argv)
    if args.fn(args) is False:
        sys.exit(1)


if __name__ == "__main__":
    main()
