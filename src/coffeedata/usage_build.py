"""The usage reports' build: the private dbt project dbt_usage/ over the private usage dataset, into its own
database file, build/usage.duckdb (design sections 0, 3-6; docs/usage/README.md).

Like the importers' derived view (importers.py), it is a project and a database of their own: the main build
(dbt/), the release, the public tables and their contracts, the site, the public export, Snowflake and the MCP
server never read either (tests/test_usage_dbt.py). The raw events and the pinned geo files are only read.

Before dbt runs, the geo files config/geo.lock names are found in the cache (build/geo/) or copied from the usage
dataset, and each one's sha256 is checked: a file that isn't the locked one stops the build. dbt then reads exactly
those files, and ops_usage_build records the lock. Same raw plus same lock gives the same rows.

Before any of that, `events_state` reads the dataset's event file names (never a file) for the newest stored day,
and `events_alert` turns it into the `prod:usage-events` triage alert: is the collector storing anything? A dataset
with no event at all is reported there, and the build is not attempted (there is nothing to build from).

The detector (dbt_usage/tests/search_text_looks_personal.sql) fails the build when any search looks like an email,
phone or card number. `detector_alert` turns its counts into a triage alert that says "N searches in week W matched
the email pattern" and nothing more: the issue is in a public repository, so it never holds the text.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from . import geo
from .importers import MAIN_DB, PUBLIC_FOLDERS, SERVED_DB

DBT_PROJECT = "dbt_usage"
# The private database's one name and place, relative to the checkout; the project refuses any other but the one
# covenant builds, in its own folder beside it while it runs (BUILDS; only_into in dbt_usage/covenant.yaml).
DB = "build/usage.duckdb"
BUILDS = "build/usage-build"
# Where the locked geo files are kept between builds (not committed: build/ is ignored).
GEO_CACHE = "build/geo"
# Where dbt's output goes by default: never the console (usage_build.build).
DBT_LOG = "build/usage-dbt.log"
# The raw events under the usage dataset's root (design section 0: events/day=YYYY-MM-DD/batch=<id>.parquet).
EVENTS_GLOB = "events/*/*.parquet"
PATTERNS = ("email", "phone", "card")
DETECTOR = "search_text_looks_personal"
ALERT_KEY = "prod:usage-search-text"
DBT_WORK_SUFFIXES = ("__dbt_tmp", "__dbt_backup")

# The checkout: the project lives here, and DB and GEO_CACHE are relative to it (the tests point ROOT elsewhere).
ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / DBT_PROJECT


def dataset() -> str:
    """The usage dataset: COFFEEDATA_USAGE (a local folder, or hf://datasets/<owner>/<name>), else ./lake-usage."""
    return os.environ.get("COFFEEDATA_USAGE") or "lake-usage"


def sources(root: str) -> list[str]:
    """The raw event globs: the dataset's, when it has any events (DuckDB fails on a glob with no match)."""
    if "://" in root:
        return [f"{root.rstrip('/')}/{EVENTS_GLOB}"]
    base = Path(root)
    return [str(base.resolve() / EVENTS_GLOB)] if any(base.glob(EVENTS_GLOB)) else []


EVENTS_KEY = "prod:usage-events"
# The newest stored event may be this many days old before the alert fires: dbt's own freshness warning
# (dbt_usage/tests/usage_events_are_fresh.sql; tests/test_usage_health.py ties the two). A warning only: a quiet
# few days on a small site is possible, and the quietest week isn't known until the collector has run for 8.
EVENTS_FRESH_DAYS = 3
_EVENT_FILE = re.compile(r"events/day=(\d{4}-\d{2}-\d{2})/[^/]+\.parquet")


class NotListed(Exception):
    """The usage dataset's files couldn't be listed, so nothing can be said about its events; the message says why
    and holds no token and no dataset name."""


def _remote_names(root: str) -> list[str]:
    """The Hub dataset's file names, listed with HF_TOKEN. NotListed says why when they can't be."""
    token = os.environ.get("HF_TOKEN") or None
    if token is None:
        raise NotListed("no Hub token (HF_TOKEN): the usage dataset is private")
    from huggingface_hub import HfApi
    from huggingface_hub.errors import RepositoryNotFoundError

    from .importers import _hub

    repo = root.removeprefix("hf://datasets/").split("@")[0].strip("/")
    try:
        return list(_hub(HfApi(token=token).list_repo_files, repo, repo_type="dataset"))
    except RepositoryNotFoundError:
        raise NotListed(
            'the Hub answered "not found": COFFEEDATA_USAGE names the wrong dataset, or the token can\'t read it'
        ) from None
    except Exception as e:
        # a rejected token, an outage, no network: the error's type only, since its message can name the dataset
        raise NotListed(f"the Hub call failed ({type(e).__name__})") from None


def events_state(root: str | None = None) -> dict[str, Any]:
    """The usage dataset's stored event days, from its file names alone (events/day=<YYYY-MM-DD>/<file>.parquet;
    no file is opened): {"days": how many days have a file, "newest": the latest such day or None}. A local folder is
    globbed; an hf:// dataset is listed with HF_TOKEN. Raises NotListed when it can't be listed: no token, or a
    dataset the Hub calls "not found" (which it answers alike for a wrong name and a token that can't read it)."""
    root = root or dataset()
    if "://" not in root:
        base = Path(root)
        names = [p.relative_to(base).as_posix() for p in base.glob(EVENTS_GLOB)]
    else:
        names = _remote_names(root)
    days = set()
    for name in names:
        if m := _EVENT_FILE.fullmatch(name):
            try:
                days.add(date.fromisoformat(m.group(1)))
            except ValueError:
                continue  # not a real date (a schema file's 0000-00-00): not a stored day
    return {"days": len(days), "newest": max(days).isoformat() if days else None}


def events_alert(state: dict[str, Any], today: str) -> dict:
    """The triage alert for the stored events: firing when the dataset holds no event at all, or its newest stored
    day is more than EVENTS_FRESH_DAYS before `today`. It says which, and carries a day and statuses only: never a
    count of events or visits (the repository is public)."""
    newest = state.get("newest")
    age = (date.fromisoformat(today) - date.fromisoformat(newest)).days if newest else None
    stale = age is not None and age > EVENTS_FRESH_DAYS
    if newest is None:
        summary = (
            "The usage dataset holds no event file: the collector has stored nothing. Either no page has sent it an "
            "event, or it refused or lost every one; its own log says which."
        )
    elif stale:
        summary = (
            f"The newest stored usage event is from {newest}, {age} days before this check (more than "
            f"{EVENTS_FRESH_DAYS}): the collector has stopped storing, or nobody has visited since."
        )
    else:
        summary = ""
    return {
        "key": EVENTS_KEY, "kind": "prod", "title": "usage: the collector isn't storing events",
        "severity": "warning", "firing": newest is None or stale, "summary": summary,
        "source": "src/coffeedata/usage_build.py",
        "checks": [
            {"name": "an event is stored", "status": "ok" if newest else "warning"},
            {"name": f"newest stored day within {EVENTS_FRESH_DAYS} days",
             "status": "warning" if newest is None or stale else "ok"},
        ],
        "context": {"newest stored day": newest or "none"},
        "steps": [
            "Read the collector's log in Cloud Logging (the `registry-coffee-usage` service; docs/app/RUNNING.md, "
            "Usage): its flush lines say whether requests arrived and why any were refused or lost. No request at "
            "all: check config/usage.toml's collector_url against the service's address, and the pages' CSP.",
            "Requests refused: the reason is in the line's fields (a foreign origin, no address). Events lost: the "
            "`usage_dropped` alert has emailed too; check the collector's Hub token.",
            "A quiet week needs nothing. This issue closes at the next check that finds an event stored within "
            f"{EVENTS_FRESH_DAYS} days (`gh workflow run usage-health` checks now).",
        ],
    }  # fmt: skip


BUILD_KEY = "prod:usage-build"
CATALOG = "served catalog read"
# build_alert's checks, in the order a build reaches them: one a stage, so a new cause changes the issue's fingerprint
# (triage comments on it) and a later stage that wasn't reached is left out, not called ok.
BUILT, DETECTED, CHECKED = "reports built", "search-text detector ran", "report checks passed"


UNFINISHED = "The usage reports weren't built: the build stopped before it finished."


def build_alert(stages: dict[str, str | None]) -> dict:
    """The triage alert for the reports themselves, from each stage reached and its failure (None: it passed): firing
    with every failure in its summary when their tables weren't built or weren't fully checked (build_stages,
    build_failure, UNFINISHED; never an exception's own text)."""
    failures = [f for f in stages.values() if f]
    return {
        "key": BUILD_KEY, "kind": "prod", "title": "usage: the reports didn't build or pass their checks",
        "severity": "warning", "firing": bool(failures), "summary": " ".join(failures),
        "source": "src/coffeedata/usage_build.py",
        "checks": [{"name": name, "status": "warning" if failure else "ok"} for name, failure in stages.items()],
        "steps": [
            "A pinned geo file is missing or isn't the locked one: run the usage-geo workflow (Actions, usage-geo, "
            "`main`), which uploads the files, then pin the lock it prints in a PR (docs/usage/README.md, \"The geo "
            "database\"). One that couldn't be downloaded: re-run the check first.",
            "dbt's models or a check failed: its output stays on the runner, so reproduce on a private copy of the "
            "usage dataset (`COFFEEDATA_USAGE=<folder> uv run coffeedata usage-build`) and read build/usage-dbt.log. "
            "Never paste it anywhere public.",
            "The served release couldn't be read: check the LAKE_URL variable, then re-run the check.",
            "Re-run by hand once fixed (`gh workflow run usage-health`); this issue closes when the reports build and "
            "every check passes.",
        ],
    }  # fmt: skip


def build_failure(e: Exception) -> str:
    """Why a build that raised stopped, in words safe for a public issue: a geo problem's own message (it names a
    file from config/geo.lock and hashes), else the error's type only."""
    if isinstance(e, geo.GeoFileError):
        return f"The usage reports weren't built: {e}."
    return f"The usage reports weren't built: the build stopped with {type(e).__name__}."


def build_stages(
    passed: bool, built: bool, found: list | None, bad: list[str] | None
) -> dict[str, str | None]:
    """build_alert's stages for a build that ran to its end: whether dbt passed, whether the database exists,
    detector_counts (None: it couldn't run) and failed_checks (None: no results to read). A match the detector found
    is its own alert's, so its failure alone isn't one here."""
    if not built:
        return {BUILT: "The usage reports weren't built: dbt's models failed."}
    others = [name for name in bad or [] if name != DETECTOR]
    checked = None
    if others:
        checked = f"These report checks failed: {', '.join(others)}."
    elif bad is None or (not passed and not bad):
        checked = "The report checks didn't all run."
    detected = "The search-text detector couldn't run, so no search was checked." if found is None else None
    return {BUILT: None, DETECTED: detected, CHECKED: checked}


def fetcher(root: str) -> Callable[[str, Path], None]:
    """How a locked geo file is copied into the cache: from a local dataset folder, or downloaded (read-only) from the
    Hub dataset."""
    if "://" not in root:

        def copy(name: str, dest: Path) -> None:
            src = Path(root) / name
            if not src.is_file():
                raise geo.GeoFileError(f"{name}, pinned in config/geo.lock, is not in the usage dataset")
            dest.write_bytes(src.read_bytes())

        return copy

    def download(name: str, dest: Path) -> None:
        from huggingface_hub import hf_hub_download
        from huggingface_hub.errors import RemoteEntryNotFoundError

        repo = root.removeprefix("hf://datasets/").strip("/")
        try:
            got = hf_hub_download(
                repo_id=repo, filename=name, repo_type="dataset", local_dir=str(dest.parent / ".hub")
            )
        except RemoteEntryNotFoundError:
            raise geo.GeoFileError(
                f"{name}, pinned in config/geo.lock, is not in the usage dataset"
            ) from None
        except Exception as e:  # an outage or a refused call says nothing about whether the file is there
            raise geo.GeoFileError(f"{name} couldn't be downloaded ({type(e).__name__})") from None
        Path(got).replace(dest)

    return download


def models() -> set[str]:
    """The names of the usage project's models: the only tables its database may hold."""
    return {p.stem for p in (PROJECT / "models").rglob("*") if p.suffix in (".sql", ".py")}


def private_db() -> Path:
    """The private database's path, after checking that it isn't a link, a public build's database or inside a
    folder a public job uploads (ValueError otherwise)."""
    root = ROOT.resolve()
    db, builds = root / DB, root / BUILDS
    for part in (Path(DB), Path(BUILDS), *list(Path(DB).parents)[:-1]):
        if (root / part).is_symlink():
            raise ValueError(f"{root / part} is a link; the usage database is a file of its own, at {db}")
    bases = {root, Path.cwd().resolve()}
    named = (MAIN_DB, SERVED_DB, os.environ.get("COFFEEDATA_DB") or MAIN_DB)
    if db in {(b / p).resolve() for b in bases for p in named}:
        raise ValueError(f"{db} is a public build's database; the usage reports have their own")
    folders = [(b / f).resolve() for b in bases for f in PUBLIC_FOLDERS]
    if (export := os.environ.get("PUBLIC_EXPORT_URL")) and "://" not in export:
        folders.append(Path(export).resolve())
    if any(p.is_relative_to(f) for f in folders for p in (db, builds)):
        raise ValueError(f"{db} is inside a folder a public job uploads")
    return db


# What the reports read of the served release (dbt_usage/contracts/handed_files.odcs.yaml).
CATALOG_COLUMNS = {
    "dim_roaster": ("roaster_id", "roaster_name", "city", "state"),
    "dim_coffee": ("coffee_id", "title", "origin_country", "process"),
}


def served_catalog(folder: Path) -> tuple[dict[str, str], str | None]:
    """The two catalog tables of the release customers get now, copied from $COFFEEDATA_LAKE (read only) into
    `folder`, and why there are none, in words safe for a public issue. A catalog that can't be read stops no
    build: the search-text detector must still run."""
    from . import quality
    from .lake import Lake

    folder.mkdir(parents=True, exist_ok=True)
    missed = "so no click was checked against the catalog and every word of a search counted as unknown."
    try:
        lake = Lake(read_only=True)
        release = quality.served(lake)
        if release is None:
            return {}, f"The lake serves no release, {missed}"
        files, con = quality.release_files(lake, release["build_id"]), lake.connect()
        for table, columns in CATALOG_COLUMNS.items():
            con.execute(
                f"copy (select {', '.join(columns)} from read_parquet(?, hive_partitioning = false)) "
                f"to '{str(folder / f'{table}.parquet').replace("'", "''")}' (format parquet)",
                [files[table]],
            )
    except Exception as e:  # noqa: BLE001 - duckdb's, the Hub's and the network's errors; a message can hold a URL
        return {}, f"The served release couldn't be read ({type(e).__name__}), {missed}"
    return {table: str((folder / f"{table}.parquet").resolve()) for table in CATALOG_COLUMNS}, None


def catalog_of(
    given: Path | None, served: bool, folder: Path
) -> tuple[dict[str, str], dict[str, str | None]]:
    """The catalog a build is given, a folder's or the served release's, and the served one's stage of build_alert."""
    if served:
        catalog, problem = served_catalog(folder)
        return catalog, {CATALOG: problem}
    return {t: str((given / f"{t}.parquet").resolve()) for t in CATALOG_COLUMNS} if given else {}, {}


def handed(lock: dict, local: dict[str, Path], catalog: dict[str, str], folder: Path) -> dict[str, dict]:
    """The files of a build beside the events, by the table each is read as (dbt_usage/contracts/handed_files.odcs.yaml):
    the verified geo files, what the lock says of them (written into `folder`), and the served release's two tables,
    without a file where no release is given."""
    said = [
        {"geo_key": k} | {f: lock[k][f] for f in ("file", "release", "sha256")}
        for k in (geo.DBIP, geo.CITIES)
    ]
    folder.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(said), folder / "geo_lock.parquet")
    named = {
        "geo_ranges": local[geo.DBIP],
        "geo_cities": local[geo.CITIES],
        "geo_lock": folder / "geo_lock.parquet",
        "catalog_roasters": catalog.get("dim_roaster"),
        "catalog_coffees": catalog.get("dim_coffee"),
    }
    return {
        table: {f"{table}.parquet": Path(path).resolve()} if path else {} for table, path in named.items()
    }


def build(
    root: str | None = None,
    lock_path: Path = geo.LOCK,
    catalog: dict[str, str] | None = None,
    today: str = "",
    target: Path | None = None,
    log: Path | None = None,
) -> bool:
    """Verify the locked geo files, then have covenant build dbt_usage/ (private_build.py) into DB (replaced: derived,
    always rebuilt from raw). Refuses a database holding anything but this project's tables. Models are built first
    and then every test runs, as in the main build: a failing check (the detector above all) never stops a report
    from being built. A model that fails leaves no database: the reports and the detector would read a half-built one
    as if it were whole. dbt's unit tests check the SQL over hand-written rows, so they run only when asked. dbt's
    output goes to `log` (DBT_LOG by default), never the console: a failing query's error can quote a value it read
    (a search), and CI's log is public. Returns whether every model and test passed."""
    import duckdb

    from . import private_build

    root = root or dataset()
    lock = geo.read_lock(lock_path)
    local = geo.locate(
        lock, ROOT / GEO_CACHE, fetcher(root)
    )  # ValueError on a file that isn't the locked one
    db = private_db()
    if db.exists():
        with duckdb.connect(str(db), read_only=True) as con:
            tables = {
                t for (t,) in con.execute("select table_name from information_schema.tables").fetchall()
            }
        own = models()
        if foreign := {t for t in tables if t not in own and not any(
                t.endswith(s) and t[: -len(s)] in own for s in DBT_WORK_SUFFIXES)}:  # fmt: skip
            raise ValueError(
                f"{db} holds tables the usage project doesn't own ({', '.join(sorted(foreign))})"
            )
    builds = ROOT.resolve() / BUILDS
    private_build.clear(db, builds)
    if "://" in root:
        files = private_build.fetched(root, EVENTS_GLOB, builds)
    else:
        files = private_build.under(Path(root), EVENTS_GLOB)
    given = {"usage_events": files} | handed(lock, local, catalog or {}, builds / "given")
    private = private_build.Private(DBT_PROJECT, db, builds, given, {"today": today})
    return private_build.build(private, target=target, log=log or ROOT / DBT_LOG).passed


def run_counts(target: Path) -> dict[str, dict[str, int]]:
    """How many of the build's nodes ended in each status, by kind (model, test, unit_test, ...), over both steps'
    run_results: counts only, never a node's message (a failing query's error can quote a value)."""
    counts: dict[str, dict[str, int]] = {}
    for name in ("models", "tests"):
        try:
            results = json.loads((target / f"run_results.{name}.json").read_text())["results"]
        except (OSError, ValueError, KeyError):
            continue
        for r in results:
            kind = str(r.get("unique_id", "")).split(".")[0] or "unknown"
            counts.setdefault(kind, {}).setdefault(str(r.get("status")), 0)
            counts[kind][str(r.get("status"))] += 1
    return counts


def failed_checks(target: Path, statuses: tuple[str, ...] = ("fail", "error")) -> list[str] | None:
    """The names of the tests that failed or errored (or ended in another of `statuses`), or None when the test step
    left no results to read: names from this repository's files, never a result's message."""
    try:
        results = json.loads((target / "run_results.tests.json").read_text())["results"]
    except (OSError, ValueError, KeyError):
        return None
    bad = [str(r.get("unique_id", "")).split(".") for r in results if r.get("status") in statuses]
    return sorted({parts[2] if len(parts) > 2 else "unknown" for parts in bad})


def warned(target: Path) -> str:
    """The names of the checks that warned, for the command's output."""
    return ", ".join(failed_checks(target, ("warn",)) or []) or "none"


def detector_counts(db: Path, target: Path) -> list[tuple[str, str, int]]:
    """(week, pattern, searches) per week and pattern the detector matched, from its compiled SQL run against the
    built database: counts only, never a search's text (the query returns no text column)."""
    import duckdb

    compiled = next((target / "compiled").rglob(f"{DETECTOR}.sql"), None)
    if compiled is None:
        raise ValueError(f"no compiled {DETECTOR} in {target}")
    with duckdb.connect() as con:
        # dbt named the database as covenant had it (warehouse.duckdb) in what it compiled
        con.execute(f"attach '{str(db).replace("'", "''")}' as warehouse (read_only)")
        rows = con.execute(
            f"select cast(week as varchar), pattern, searches from ({compiled.read_text()})"
        ).fetchall()
    return sorted((str(w), str(p), int(n)) for w, p, n in rows)


def detector_alert(counts: list[tuple[str, str, int]]) -> dict:
    """The triage alert (coffeedata.triage usage) for the detector's counts: firing when any is above 0. Its checks
    are the three patterns, its summary "N searches in week W matched the <pattern> pattern"; no text, ever. When it
    couldn't run there are no counts and no alert: build_alert says so, and an open issue stays open."""
    lines = [f"{n} searches in week {w} matched the {p} pattern" for w, p, n in counts if n > 0]
    hit = {p for _w, p, n in counts if n > 0}
    return {
        "key": ALERT_KEY,
        "kind": "prod",
        "title": "usage: searches that look like personal data",
        "severity": "critical",
        "firing": bool(lines),
        "summary": "; ".join(lines) if lines else "no search matched a personal-data pattern",
        "source": f"{DBT_PROJECT}/tests/{DETECTOR}.sql",
        "checks": [{"name": f"{p} pattern", "status": "critical" if p in hit else "ok"} for p in PATTERNS],
        "steps": [
            "The searches are stored as typed (design section 3). Decide whether to scrub search text at collection; "
            "the counts above are all this issue will ever hold.",
            "Never paste a search's text here or anywhere public: read it, if needed, on a private copy of the usage "
            "dataset.",
        ],
    }


def judge(
    passed: bool, db: Path, target: Path, catalog: dict[str, str | None] | None = None
) -> tuple[dict, dict | None]:
    """A finished build's two alerts, build_alert's and the detector's: the second is None when it couldn't run.
    `catalog`: the stage of the served catalog, when this build was to read it."""
    import duckdb

    built, found = db.exists(), None
    if built:
        try:
            found = detector_counts(db, target)
        except (duckdb.Error, ValueError):
            found = None
    outcome = build_alert((catalog or {}) | build_stages(passed, built, found, failed_checks(target)))
    return outcome, None if found is None else detector_alert(found)
