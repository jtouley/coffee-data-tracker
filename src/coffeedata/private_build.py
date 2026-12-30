"""How covenant builds a private dbt project: dbt_usage/ (usage_build.py) and dbt_importers/ (importers.py).

Each is a covenant project of its own (its folder's covenant.yaml), never part of the main build (build.py). covenant
gives dbt this build's raw files and nothing else of the dataset, holds the result to its gate and writes what dbt says
to a file. What a caller keeps of a build is its database, moved to the project's one fixed place, dbt's results and
its log. covenant's own folder is there only while a build runs: these databases are always rebuilt from raw, and a raw
file that was fetched is never left on this machine.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from covenant.build import run, steps
from covenant.build.staged import Staged
from covenant.lake import fixed
from covenant.lake.huggingface import HuggingFace
from covenant.project import Project

from .build import DATASETS, At

# The projects' place: covenant.yaml's paths are relative to it.
CHECKOUT = Path(__file__).resolve().parents[2]
# How a record starts in dbt's log file: its time and level, or the rule above a run.
RECORD = re.compile(r"(\x1b\[0m)?(\d\d:\d\d:\d\d\.\d+ \[(?P<level>\w+) *\]|={5,} )")


@dataclass(frozen=True)
class Private:
    """One private build: the dbt project's folder, the database it replaces, covenant's folder while it builds
    (`home`), the raw tables' files by their name in each table's folder, and dbt's variables, those that name a file
    of this machine under `paths`."""

    folder: str
    db: Path
    home: Path
    files: Mapping[str, Mapping[str, Path]]
    vars: Mapping[str, Any] = field(default_factory=dict)
    paths: Mapping[str, Path] = field(default_factory=dict)


@dataclass(frozen=True)
class Ended:
    """Whether every model was built, and whether every check passed too."""

    built: bool
    passed: bool


def clear(db: Path, home: Path) -> None:
    """Remove a build's database, its write-ahead log and covenant's folder: all of it is derived from raw."""
    db.unlink(missing_ok=True)
    db.with_name(db.name + ".wal").unlink(missing_ok=True)
    shutil.rmtree(home, ignore_errors=True)


def under(root: Path, glob: str) -> dict[str, Path]:
    """The files of a dataset's folder on this machine that a table's glob names, by their name in the table's own."""
    folder = root / PurePosixPath(glob).parts[0]
    return {p.relative_to(folder).as_posix(): p.resolve() for p in sorted(root.glob(glob))}


def fetched(url: str, glob: str, home: Path) -> dict[str, Path]:
    """The same of a private dataset on the Hub (hf://datasets/<owner>/<name>, or @<revision>), read at one state of
    it. The files are kept in covenant's folder, which goes with the build. An error says no more than its kind: the
    client's own words name the dataset, and the console can be a public log."""
    from huggingface_hub.utils import are_progress_bars_disabled, disable_progress_bars, enable_progress_bars

    name, _, revision = url.removeprefix(DATASETS).strip("/").partition("@")
    quiet = are_progress_bars_disabled()
    disable_progress_bars()  # they name each file
    try:
        store = At(revision) if revision else HuggingFace()
        held = fixed.fetch(store, name, [glob], home / "files")
    except Exception as e:
        shutil.rmtree(home, ignore_errors=True)  # what had come already
        raise RuntimeError(f"the private dataset's files could not be read ({type(e).__name__})") from None
    finally:
        if not quiet:
            enable_progress_bars()
    folder = PurePosixPath(glob).parts[0]
    return {n: p for n, p in held.under(folder).items() if PurePosixPath(folder, n).full_match(glob)}


def project(folder: str, *, unit_tests: bool = False) -> Project:
    """The private project as covenant sees it, with dbt's unit tests where they are asked for."""
    found = Project.load(CHECKOUT, config=CHECKOUT / folder / "covenant.yaml")
    made = found.config.build.model_copy(update={"unit_tests": unit_tests})
    here = Project(found.root, found.config.model_copy(update={"build": made}))
    here.config_path = found.config_path
    return here


def build(given: Private, *, target: Path | None, log: Path, unit_tests: bool = False) -> Ended:
    """Build the project and move its database to `given.db`, where nothing may stand. One whose models were all built
    is kept though a check failed; anything less is removed. dbt's results are copied into `target`, as
    run_results.<step>.json where the models and the tests ran apart, with the compiled SQL. All it said goes to
    `log`, never to the console: a failing query's error can quote a value it read.

    covenant's refusals before dbt ran (a generated file that is stale, a contract that doesn't load) are raised, as
    they name this repository's files only. Anything raised once it ran goes to `log` too: the caller has the counts."""
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("")
    why = ""
    try:
        found = project(given.folder, unit_tests=unit_tests)
        try:
            with log.open("a") as out, redirect_stdout(out), redirect_stderr(out):
                run.build(found, given.home, staged=Staged(given.files, given.vars, given.paths))
        except Exception as e:  # DuckDB's too, which can quote a value
            if not _folders(given.home):
                raise
            why = f"{type(e).__name__}: {e}"
        passed = not why
        (made,) = _folders(given.home)
        _said(made, why, log)
        *models, tests = steps.targets(found, made)
        built = passed or bool(models and _whole(models[0]))
        if target is not None:
            _results(models, tests, target, whole=built)
        if built:
            warehouse = made / "warehouse.duckdb"
            warehouse.chmod(0o644)  # covenant seals the ones it serves
            warehouse.replace(given.db)
        return Ended(built, passed)
    finally:
        shutil.rmtree(given.home, ignore_errors=True)


def _folders(home: Path) -> list[Path]:
    """The folder of the build dbt ran in: there is one at most, as covenant's folder starts empty."""
    return [f for f in (home / "builds").glob("build-*") if (f / "logs").is_dir()]


def _said(made: Path, why: str, log: Path) -> None:
    """What dbt said, and covenant's reason where the build didn't pass. dbt's own file also holds every query it ran,
    which is of no use here: those lines are left out."""
    kept = True
    with log.open("a", encoding="utf-8") as out:
        for said in sorted((made / "logs").iterdir()):
            for line in said.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True):
                if starts := RECORD.match(line):
                    kept = starts["level"] not in (None, "debug")
                if kept:
                    out.write(line)
            kept = True
        out.write(f"{why}\n" if why else "")


def _whole(models: Path) -> bool:
    """Whether every model dbt was to build was built."""
    try:
        results = json.loads((models / "run_results.json").read_text())["results"]
    except (OSError, ValueError, KeyError):
        return False
    return bool(results) and all(r.get("status") == "success" for r in results)


def _results(models: list[Path], tests: Path, target: Path, *, whole: bool) -> None:
    """The results of each step. Of the tests that ran on a database with a model missing, none: they say nothing."""
    named = {"run_results.json": tests}
    if models:
        named = {"run_results.models.json": models[0], "run_results.tests.json": tests}
    target.mkdir(parents=True, exist_ok=True)
    for name, folder in named.items():
        (target / name).unlink(missing_ok=True)
        wanted = whole or folder is not tests or not models
        if wanted and (folder / "run_results.json").is_file():
            shutil.copyfile(folder / "run_results.json", target / name)
    shutil.rmtree(target / "compiled", ignore_errors=True)
    if (tests / "compiled").is_dir():
        shutil.copytree(tests / "compiled", target / "compiled")
