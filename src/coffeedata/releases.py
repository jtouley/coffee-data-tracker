"""What this repository's own readers take of a build (covenant.yaml, `exports:`): the admin, the app, the site, the
MCP server and dbt's own history read these files and know nothing of covenant.

A push calls `files` for every run of dbt since the last one, a draft's and a failed one's too, and for every time a
build was served:

- a run: its rows of `builds`, and its release under releases/run_date=.../build=.../ (quality.record_build).
- a move: a row of serving_log, and for the build in use marts/release.parquet, which names it.

The marts themselves (marts/<table>.parquet) are covenant's to write, by the paths in covenant.yaml.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from covenant.build import kept, release
from covenant.build.steps import MODELS, TARGET
from covenant.lake.exports import Event

from . import quality
from .lake import SCHEMAS, Lake

# covenant's word for a move, and serving_log's (quality.SERVING_ACTIONS). A draft is published whatever it takes from
# customers, which covenant calls accept_shrink where that is more than a release may take by itself (_move).
ACTIONS = {"serve": "serve", "accept_shrink": "serve", "serve_draft": "publish", "rollback": "rollback",
           "reexport": "reexport"}  # fmt: skip
# The reason in covenant's log for a release that an image from before covenant served (build.ready).
TAKEN_UP = "served by an image from before covenant"


def files(event: Event, folder: Path) -> dict[str, Path]:
    """The files of one event, by their name in the lake."""
    record = _record(event.directory)
    if event.kind == "run":
        return _run(event, record, folder)
    # What covenant only took over is already in serving_log, by the build that served it: the release in use when
    # covenant began, and one that an image from before it served since.
    if event.entry["action"] == "serve" and (
        "adopted" in record["notes"] or event.entry["reason"] == TAKEN_UP
    ):
        return {}
    return _move(event, record, folder)


def _record(directory: Path) -> dict[str, Any]:
    """What covenant wrote of a build, whether it passed or not."""
    path = next((p for n in ("manifest.json", "failure.json") if (p := directory / n).is_file()), None)
    found = json.loads(path.read_text(encoding="utf-8")) if path else {}
    return {"passed": path is not None and path.name == "manifest.json", "notes": {}, "attached": {}} | found


def _results(directory: Path, step: str) -> dict[str, Any]:
    try:
        found: dict[str, Any] = json.loads(
            (directory / step / "run_results.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):  # a step that crashed before it wrote them
        return {}
    return found


def _run(event: Event, record: dict[str, Any], folder: Path) -> dict[str, Path]:
    notes, results = record["notes"], [_results(event.directory, step) for step in (MODELS, TARGET)]
    extra: list[dict[str, Any]] = []
    if draft := notes.get("draft"):
        extra.append({"kind": "draft", "unique_id": draft})
    # It passed, and waits for the owner: no later build is compared with it until it is served (int_past_builds).
    if any(
        e["action"] == "hold" and e["build_id"] == event.build_id
        for e in release.serving_log(event.directory.parent)
    ):
        extra.append({"kind": "held", "unique_id": "build"})
    if snapshot := record["attached"].get("decisions"):
        extra.append({"kind": "snapshot", "unique_id": snapshot["snapshot_id"], "checksum": notes["decisions_sha256"],
                      "rows": len(snapshot["decisions"]), "payload": json.dumps(snapshot, sort_keys=True)})  # fmt: skip
    scratch = Lake(str(folder / "lake"))
    quality.record_build(
        scratch, event.directory / kept.WAREHOUSE, notes["run_date"], event.directory / TARGET / "manifest.json",
        results, record["passed"], event.build_id, sum(r.get("elapsed_time") or 0 for r in results), tuple(extra),
        verdicts=notes["verdicts"], built_at=datetime.fromisoformat(event.entry["at"]), lake_url=notes["lake"],
    )  # fmt: skip
    return _named(scratch, ("releases/**/*.parquet", "builds/run_date=*/*.parquet"))


def _named(scratch: Lake, patterns: Iterable[str]) -> dict[str, Path]:
    return {p.relative_to(scratch.root).as_posix(): p for g in patterns for p in scratch.root.glob(g)}


def _run_date(event: Event, record: dict[str, Any]) -> date:
    """The week a build checked: as it was noted, or for one from before covenant as its rows say."""
    import duckdb

    if noted := record["notes"].get("run_date"):
        return date.fromisoformat(noted)
    with duckdb.connect(str(kept.tables_file(event.directory)), read_only=True) as con:
        row = con.execute("select max(release_run_date) from dim_roaster").fetchone()
    if not (row and row[0]):
        raise ValueError(f"release {event.build_id} doesn't say which run it checked")
    found: date = row[0]
    return found


def _why(event: Event, record: dict[str, Any], run_date: date) -> str:
    """The owner's words, without what covenant adds of its own; the weekly build has none."""
    action, reason = event.entry["action"], str(event.entry["reason"]).split(" [")[0]
    said = f"build for {run_date}" if action == "serve" else reason
    override = (record["notes"].get("verdicts") or {}).get("rules_only_override")
    return f"{said} [rules only, allowed by {override}]" if override else said


def _move(event: Event, record: dict[str, Any], folder: Path) -> dict[str, Path]:
    import pyarrow as pa
    import pyarrow.parquet as pq

    entry, run_date = event.entry, _run_date(event, record)
    at = datetime.fromisoformat(entry["at"]).astimezone(UTC)
    reason, run = _why(event, record, run_date), entry.get("run")
    published = entry["action"] == "accept_shrink" and "draft" in record["notes"] and record["notes"]["draft"]
    row = {
        "served_at": at, "action": "publish" if published else ACTIONS[entry["action"]], "build_id": event.build_id, "run_date": run_date,
        "reason": reason, "actor": entry["who"], "previous_build_id": entry["from"],
        "ci_run_id": run.rsplit("/", 1)[-1] if run else None, "ci_run_url": run,
    }  # fmt: skip
    # Named by what it says, so a push that is tried again writes the same file.
    mark = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()[:6]
    log = folder / "serving_log.parquet"
    pq.write_table(pa.Table.from_pylist([row], SCHEMAS["serving_log"]), log)
    out = {f"serving_log/serve_id={at:%Y%m%dT%H%M%S}-{mark}.parquet": log}
    if event.in_use:
        pointer = folder / "release.parquet"
        now = {"build_id": event.build_id, "run_date": str(run_date), "served_at": at, "reason": reason}
        pq.write_table(pa.Table.from_pylist([now]), pointer)
        out["marts/release.parquet"] = pointer
    return out
