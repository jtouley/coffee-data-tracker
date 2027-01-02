"""The main build, made and kept by covenant: what this repository gives it, and what it asks of it.

covenant pins the lake's files, runs dbt, holds the result to its gate, serves it and remembers it. This module says
which files, variables and documents a build is made from (`inputs`), and starts a build (`make`), a publish, a
rollback and a push. What the site, the app and the admin read of a build is written by the push (releases.py), in
one commit with covenant's own record of what is served, so no reader finds one without the other.

covenant's own folder (`home`) is on this machine only. A job starts with an empty one: `ready` brings the build in
use from the dataset, and the first time ever it takes in the release that was served before covenant.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from covenant.build import kept, release, run
from covenant.build import part as partly
from covenant.build.adopt import adopt
from covenant.build.staged import Staged
from covenant.contracts import load_tables
from covenant.files import read_records
from covenant.lake import fixed, remote
from covenant.lake.folder import Folder
from covenant.lake.huggingface import HuggingFace
from covenant.project import Project, Remote

from . import lake as lakes
from . import lineage, quality, releases
from .lake import GLOBS, Lake
from .lake import builds_home as home

log = logging.getLogger(__name__)

DATASETS = "hf://datasets/"
CACHE = Path("build/lake-files")  # the dataset's files a build read, by their content
GATE = "verdicts_cover_catalog"
# A build from before covenant is named by its time (lake.new_batch_id).
BEFORE = re.compile(r"\d{8}T\d{6}-[0-9a-f]{6}")


class LocalLake(Folder):
    """A lake that is a folder of this machine, as covenant's store: a push writes into it as into the dataset."""

    def home(self, dataset: str) -> Path:
        return Path(os.environ.get("COFFEEDATA_LAKE") or lakes.DEFAULT_URL)


class At(HuggingFace):
    """The dataset as it was at one revision (hf://datasets/<name>@<revision>): to build it again, never to write."""

    def __init__(self, revision: str) -> None:
        super().__init__()
        self.revision = revision

    def state(self, dataset: str) -> tuple[bool, str]:
        return super().state(dataset)[0], self.revision


@dataclass(frozen=True)
class Inputs:
    """What a build is made from beside the lake's files: dbt's variables, files of this machine a variable names,
    and documents to keep with it. `notes` are remembered and decide nothing."""

    variables: Mapping[str, Any]
    paths: Mapping[str, Path] = field(default_factory=dict)
    attached: Mapping[str, Any] = field(default_factory=dict)
    notes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Made:
    """How a build ended: its id, whether its checks passed, whether it is the one in use now, and what covenant
    said where it isn't."""

    build_id: str
    passed: bool
    served: bool
    said: str = ""


def _dataset(lake: Lake) -> tuple[str, str]:
    """A remote lake's dataset and revision ('' for the newest)."""
    name, _, revision = lake.url.removeprefix(DATASETS).partition("@")
    return name, revision


def project(lake: Lake, *, rules_only: bool = False) -> Project:
    """This repository as covenant sees it, with `remote:` at the lake in use. `rules_only`: the owner's named
    override, which is refused on a remote lake (verdict.refuse_on_remote), does without the verdicts' gate."""
    found = Project.load(quality.ROOT)
    config = found.config
    if config.remote is None:
        raise ValueError("covenant.yaml has no remote:")
    held = next(iter(config.remote.datasets.values()))
    if lake.remote:
        owner, name = _dataset(lake)[0].split("/")
        there = Remote(store="huggingface", owner=owner, datasets={name: held})
    else:
        there = Remote(store=f"{__name__}:{LocalLake.__name__}", owner="local", datasets={"lake": held})
    where = {"store": there.store, "owner": there.owner, "datasets": there.datasets}
    update: dict[str, Any] = {
        "remote": config.remote.model_copy(update=where)
    }  # the rest as covenant.yaml has it
    made: dict[str, Any] = {"servable_if": []} if rules_only and not lake.remote else {}
    # An image built without its commit says so.
    if os.environ.get(lineage.IMAGE_SHA_ENV, "").strip() == lineage.UNKNOWN:
        made["commit_from"] = None
    update["build"] = config.build.model_copy(update=made)
    here = Project(found.root, config.model_copy(update=update))
    here.config_path = found.config_path
    return here


def raw_tables(found: Project) -> tuple[list[str], list[str]]:
    """The raw tables that are the lake's, and those that are one file a build is handed, by the variable that the
    contract names."""
    raw = sorted((t for t in load_tables(found).values() if t.is_raw), key=lambda t: t.id)
    handed = [t.id for t in raw if t.custom("dbtVariable")]
    return [t.id for t in raw if t.id not in handed], handed


def _under(root: Path, glob: str) -> dict[str, Path]:
    """A table's files under a lake's folder, by their name in the table's own."""
    folder = root / PurePosixPath(glob).parts[0]
    return {p.relative_to(folder).as_posix(): p for p in sorted(root.glob(glob))}


def lake_files(lake: Lake, tables: Iterable[str]) -> dict[str, dict[str, Path]]:
    """Each raw table's files by their name in its folder. A remote lake's are fetched at one state of the dataset,
    and what this machine has staged and not sent yet goes over them."""
    globs = {t: GLOBS[t] for t in tables}
    # Staged files first, as copies: another job's publish deletes what it sent, but only once the dataset has it.
    own = {t: _staged(lake, glob) for t, glob in globs.items()}
    if not lake.remote:
        return own
    name, revision = _dataset(lake)
    store = At(revision) if revision else HuggingFace()
    # covenant keeps its builds under builds/ too, so only this repository's record of them is asked for.
    patterns = ["builds/run_date=*/*.parquet" if t == "builds" else glob for t, glob in globs.items()]
    held = fixed.fetch(store, name, patterns, CACHE)
    out = {}
    for t, glob in globs.items():
        there = held.under(PurePosixPath(glob).parts[0])
        fits = {n: p for n, p in there.items() if PurePosixPath(t, n).full_match(glob)}
        out[t] = {**fits, **own[t]}
    return out


def _staged(lake: Lake, glob: str) -> dict[str, Path]:
    found = _under(lake.root, glob)
    if not lake.remote:
        return found
    copies = CACHE.parent / "staged-files" / PurePosixPath(glob).parts[0]
    shutil.rmtree(copies, ignore_errors=True)
    out = {}
    for name, path in found.items():
        (copies / name).parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(path, copies / name)
        except OSError as e:
            if not lakes.vanished(e):
                raise
            continue  # sent since it was listed, so the dataset has it
        out[name] = copies / name
    return out


def variables(lake: Lake, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """dbt's variables for the main project, with `extra` over them: the weekly build's and fetch-health's."""
    from . import registry, rules, screen_verdict, shots, verdict

    return {
        "max_failures": registry.MAX_FAILURES,
        "owner_user_id": shots.owner_user_id(),
        "verdict_model": verdict.model() or "",
        "verdict_definition": verdict.DEFINITION_VERSION,
        "screen_verdict_model": screen_verdict.model(),
        "screen_verdict_definition": screen_verdict.DEFINITION_VERSION,
        # verdicts_cover_catalog: fails a build with no verdict model, or too few listed coffees decided by one,
        # unless rules only is explicitly allowed (cmd_build's --allow-rules-only overrides this).
        "require_verdicts": not verdict.rules_only_allowed(lake.url),
        "coverage_claims": quality.coverage_claims(strict=False),  # none read: covenant holds the build
        "rules": rules.dbt_var(None),  # cmd_build passes the snapshot's settings
    } | dict(extra or {})


def _servable(lake: Lake, build_id: str) -> dict[str, str]:
    """How the verdicts' gate ended for a release from before covenant, by its own record."""
    problem, _ = quality.verdict_check(lake, build_id)
    return {GATE: "pass" if problem is None else "missing"}


def _take_in(lake: Lake, found: Project, build_id: str, *, in_use: bool = False) -> None:
    """Have a release from before covenant among its builds, from the files the lake keeps of it. As then, one that
    failed its checks isn't served, nor is a draft that was never published."""
    if build_id in quality.unpublished_drafts(lake):
        raise ValueError(f"build {build_id} is a draft that was never published: build it again")
    if build_id not in {b for b, _, ok in quality.builds(lake) if ok}:
        raise ValueError(f"the lake keeps no release {build_id} that passed its checks")
    folder = home(lake).parent / f".before-{build_id}"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    try:
        files = quality.release_files(lake, build_id)
        con = lake.connect()
        tables = {}
        for t in sorted(files.keys() & set(quality.RELEASE_TABLES)):
            src = files[t].replace("'", "''")
            con.execute(
                f"copy (from read_parquet('{src}', hive_partitioning = false)) "
                f"to '{folder / t}.parquet' (format parquet, compression zstd)"
            )
            tables[f"main.{t}"] = folder / f"{t}.parquet"
        row = con.execute(
            f"select max(built_at) from {lake.scan('builds')} where build_id = ?", [build_id]
        ).fetchone()
        con.close()
        if not (tables and row and row[0]):
            raise ValueError(f"the lake keeps no release {build_id}")
        adopt(
            found, build_id, built_at=row[0].replace(tzinfo=UTC), tables=tables, in_use=in_use,
            servable=_servable(lake, build_id), reason="a release from before covenant", lake=home(lake),
        )  # fmt: skip
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def ready(lake: Lake) -> str | None:
    """covenant's folder with the build in use in it, and that build's id. The first time ever, the release served
    before covenant is taken in, with the one before it that may be served, to go back to."""
    found, builds = project(lake), home(lake) / "builds"
    if lake.remote:
        for line in remote.run(found, home(lake), "pull", if_there=True):
            log.info("%s", line)
    if not release.latest_id(builds) and (now := (quality.served(lake) or {}).get("build_id")):
        passing = [b for b, _, ok in quality.builds(lake) if ok]
        earlier, ever = passing[: passing.index(now)] if now in passing else [], quality.ever_served(lake)
        may = (b for b in reversed(earlier) if b in ever and _servable(lake, b)[GATE] == "pass")
        if (before := next(may, None)) is not None:
            _take_in(lake, found, before)
        _take_in(lake, found, now, in_use=True)
    _take_up(lake, found)
    return release.latest_id(builds)


def _take_up(lake: Lake, found: Project) -> None:
    """Have covenant go on from the release that customers get, where another served it. An image from before covenant
    writes marts/ and serving_log and leaves covenant's own record as it was, so once this code is back the next build
    would be compared with an older release, and `rollback` would pass over the newest. A release that covenant moved
    to later than marts/release.parquet says is one that this machine has not pushed yet, and stays."""
    at, now = home(lake), quality.served(lake) or {}
    build_id, served_at = now.get("build_id"), now.get("served_at")
    moves = [e for e in release.serving_log(at / "builds") if e["action"] in release.MOVES]
    if not (build_id and served_at and moves) or build_id == release.latest_id(at / "builds"):
        return
    if served_at <= datetime.fromisoformat(moves[-1]["at"]):
        return
    _have(lake, found, build_id)
    with run.one_at_a_time(at):
        release.serve(at / "builds", build_id, reason=releases.TAKEN_UP)
    log.info("%s is served, by an image from before covenant: covenant goes on from it", build_id)


def _excused(lake: Lake, build_id: str, before: str | None) -> None:
    """Say in the log what the build's opt-outs excused (takenOut): how many rows, of how many roaster ids, and how
    many of those didn't ask themselves. Never who. Only a report, so it never stops a build."""
    import duckdb

    if before is None:  # the first build: nothing to lose
        return
    try:
        diff = home(lake) / "builds" / build_id / "diff.json"
        taken = {
            name: found["rows"]
            for name, change in json.loads(diff.read_text())["tables"].items()
            if (found := (change.get("past") or {}).get("taken")) and found["rows"]
            and change["rows"]["new"] and found["names"] <= found["most"]
        } if diff.is_file() else {}  # fmt: skip
        if not taken:
            return
        gone = " union ".join(
            f"select roaster_id from was.{t} where roaster_id not in (select roaster_id from now.{t})"
            for t in taken
        )
        with duckdb.connect() as con:
            for alias, of in (("was", before), ("now", build_id)):
                con.execute(f"attach '{warehouse(lake, of)}' as {alias} (read_only)")
            [(ids, unasked)] = con.execute(
                "select count(*), count(*) filter (where not asked) from now.main.dec_opted_out "
                f"where roaster_id in ({gone})"
            ).fetchall()
        log.info(
            "opt-outs: %d rows were excused, of %d roaster ids; %d of those didn't ask themselves",
            sum(taken.values()), ids, unasked,
        )  # fmt: skip
    except Exception as e:  # noqa: BLE001 - duckdb and IO errors vary
        log.warning("opt-outs: what was excused can't be told: %s", type(e).__name__)


def make(lake: Lake, given: Inputs, *, rules_only: bool = False, twice: bool = False) -> Made:
    """Build the lake as it is now, and serve it if it passed and `notes` name no draft. `twice` builds the same
    inputs once more with every row worked out, and fails unless both give the same tables."""
    found, at = project(lake, rules_only=rules_only), home(lake)
    runs = at / "builds" / release.RUNS
    before = len(read_records(runs))
    draft = given.notes.get("draft")
    in_use = release.latest_id(at / "builds")
    of_lake, handed = raw_tables(found)
    files = lake_files(lake, of_lake)
    files |= {t: {} for t in handed}  # covenant asks for each raw table by name
    staged = Staged(files, given.variables, given.paths, attached=given.attached)
    try:
        made = run.build(
            found, at, rebuild=twice, staged=staged, notes=given.notes,
            draft=f"draft {draft}" if draft else None,
        )  # fmt: skip
    except run.BuildHeld as e:
        # What it would take from customers, without covenant's way to serve it: here that is `rollback --to`, which
        # serves the very build that was looked at, on any day.
        said = str(e).partition(" If that is right: ")[0]
        _excused(lake, e.build_id, in_use)
        return Made(e.build_id, True, False, f"{said} If it is right: coffeedata rollback --to {e.build_id}")
    except run.BuildFailed as e:
        if len(ended := read_records(runs)) == before:
            raise  # dbt never ran, so there is no build to record
        return Made(ended[-1]["build_id"], False, False, str(e))
    _excused(lake, made.build_id, in_use)
    return Made(made.build_id, True, release.latest_id(at / "builds") == made.build_id)


def warehouse(lake: Lake, build_id: str) -> Path:
    """The file that holds a build's tables: all of them, or after a pull those that are served."""
    return kept.tables_file(home(lake) / "builds" / build_id)


def part(
    lake: Lake, select: Sequence[str], tables: Sequence[str], folder: Path, extra: Mapping[str, Any], *, over: Path,
    flags: Sequence[str] = (),
) -> partly.Part:  # fmt: skip
    """Run only the nodes `select` names, over the lake's files of `tables` (the raw ones they read) and those of
    `over`, a folder laid out as a lake. It leaves its database in `folder`: no build, and nothing is served."""
    found = project(lake)
    files = {t: held | _under(over, GLOBS[t]) for t, held in lake_files(lake, tables).items()}
    return partly.run(found, Staged(files, variables(lake, extra)), select, folder, flags=flags)


def link(lake: Lake, build_id: str, db: Path) -> None:
    """Have a build's tables at `db` as well, where the reports and the MCP server's run_sql read them."""
    source = warehouse(lake, build_id)
    db.unlink(missing_ok=True)
    if not source.is_file():
        return
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, db)
    except OSError:  # another disk
        shutil.copyfile(source, db)


def served_tables(lake: Lake, db: Path) -> Path:
    """Write the tables of the build in use to `db`, for the public export and the site."""
    import duckdb

    build_id = release.latest_id(home(lake) / "builds")
    if build_id is None:
        raise ValueError("no release is served yet")
    db.unlink(missing_ok=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db)) as con:
        con.execute("set TimeZone = 'UTC'")
        con.execute(f"attach '{warehouse(lake, build_id)}' as made (read_only)")
        for t in quality.RELEASE_TABLES:
            con.execute(f"create table {t} as from made.main.{t}")
        con.execute("detach made")
    return db


def _have(lake: Lake, found: Project, build_id: str) -> None:
    """Have a build here to go back to: from the dataset, or from the lake's files of an older release."""
    if (home(lake) / "builds" / build_id / "manifest.json").is_file():
        return
    if lake.remote:
        try:
            remote.bring(found, home(lake), build_id)
            return
        except ValueError:
            if not BEFORE.fullmatch(build_id):
                raise
    _take_in(lake, found, build_id)


def publish(lake: Lake, build_id: str, reason: str, *, rules_only: bool = False) -> None:
    """Serve a draft the owner looked at. What it takes from customers is what they decided on, so that holds nothing.
    `rules_only` as in rollback."""
    found = project(lake, rules_only=rules_only)
    _have(lake, found, build_id)
    run.serve(found, build_id, reason, home(lake), accept_shrink=True)


def rollback(lake: Lake, to: str | None, reason: str, *, rules_only: bool = False) -> str:
    """Serve an earlier release, or one that was held: `to`, or the newest in use before this one that may be served.
    The one served now (`to` 'served', or its id) is served once more, so that the next push writes its files again.
    `rules_only`: on a local lake, one whose verdicts weren't checked too."""
    found, at = project(lake, rules_only=rules_only), home(lake)
    now, asked = release.latest_id(at / "builds"), found.config.build.servable_if
    if to in ("served", now):
        if not now:
            raise ValueError("no release is served yet")
        return run.reexport(at, reason or f"reexport of {now}")
    to = to or run.previous(at, asked, lambda build_id: _have(lake, found, build_id))
    _have(lake, found, to)
    unchecked = run.read_manifest(at, to).servable.get(GATE, "pass") != "pass"
    without = [GATE] if rules_only and unchecked and not lake.remote else []
    run.rollback(at, to, reason or f"rollback from {now}", load_tables(found), asked=asked, without=without)
    return to


def push(lake: Lake) -> int:
    """Send what was built and served here, with this repository's own files of it (releases.py); how many
    lines covenant said of it. Nothing where no build was made or moved on this machine."""
    if not (home(lake) / "builds").is_dir():
        return 0
    if lake.remote and _dataset(lake)[1]:
        raise ValueError(f"{lake.url} is one revision of the dataset, which nothing is written to")
    done = list(remote.run(project(lake), home(lake), "push"))
    for line in done:
        log.info("%s", line)
    quality.forget_listings()
    return len(done)
