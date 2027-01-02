"""The build's own SQL outside a build: a model's file under dbt/models, and those it reads, run as they stand.

The crawl needs a few of the answers the build works out (which roasters are open to it, which ids are one store)
before any build has run. It takes them from the same files, so a rule has one text. Only plain models can run here:
Jinja with `ref`, `var`, `config`, `env_var` and the repository's own macros; not `run_query`, a test or a Python
model.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn

import yaml

ROOT = Path(__file__).resolve().parents[2]
DBT = ROOT / "dbt"
# The project's own macro files a model run here may call. Plain SQL: none reads the graph or the database. Every macro
# covenant ships (dbt/macros/covenant, copied there by `make contracts`) is known too, as the SQL it writes calls them:
# one that a new version adds needs no line here.
MACROS = ("roaster_alias", "clean_city", "lake")


@functools.cache
def _macros() -> str:
    files = [DBT / "macros" / f"{m}.sql" for m in MACROS]
    files += sorted((DBT / "macros" / "covenant").glob("*.sql"))
    # A file of generic tests is in dbt's own Jinja, which no model calls.
    return "\n".join(text for f in files if "{% test " not in (text := f.read_text()))


def _refuse(message: str) -> NoReturn:
    raise ValueError(message)


def _env_var(name: str, *default: str) -> str:
    """dbt's: the environment's value, else the default; without one, a variable that is not set is an error. The
    repository, which covenant's macros look for beside dbt's own folder, is found from anywhere."""
    if name in os.environ or not default:
        return os.environ[name]
    if name == "COVENANT_PROJECT":
        return str(DBT.parent)
    return default[0]


@functools.cache
def _files() -> dict[str, Path]:
    return {p.stem: p for p in (DBT / "models").rglob("*.sql")}


@functools.cache
def project_vars() -> dict[str, Any]:
    """The vars dbt/dbt_project.yml sets: what the build uses where it is told nothing else."""
    return yaml.safe_load((DBT / "dbt_project.yml").read_text())["vars"]


def macros():
    """The macros of MACROS as a jinja2 module: `macros().host_key("host")` is their SQL."""
    return _template(_macros()).module


@functools.cache
def _environment():
    import jinja2

    env = jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False, extensions=["jinja2.ext.do"])
    # `execute`: a model is run here, never only read, so a setting is judged at once.
    env.globals.update(
        env_var=_env_var, execute=True, exceptions=SimpleNamespace(raise_compiler_error=_refuse)
    )
    return env


@functools.cache
def _template(text: str):
    """Compiled once a process: a job works the roasters' state out more than once, each time from the same files."""
    return _environment().from_string(text)


class Models:
    """The models a caller asks for, as temporary tables on `con` under their own names.

    `raw` gives the SQL of a raw table, by its name, where a model reads base_<name>. `vars` stand over the project's.
    A relation of a model's name that is already on `con`, listed in `given`, is read as it is.
    """

    def __init__(
        self, con, raw: Callable[[str], str], vars: Mapping[str, Any], given: set[str] | None = None
    ):
        self.con, self.raw = con, raw
        self.vars = {**project_vars(), **vars}
        self.made = set(given or ())
        self._making: list[str] = []

    def var(self, name: str, *default: Any) -> Any:
        if name in self.vars or not default:
            return self.vars[name]
        return default[0]

    def ref(self, name: str) -> str:
        if name in self.made or name in _files():
            if name.startswith("base_") and name not in self.made:
                return self.raw(name.removeprefix("base_"))  # base_*: a raw table as its contract types it
            return self.make(name)
        raise ValueError(f"dbt has no SQL model called {name}")

    def sql(self, name: str) -> str:
        """The model's SQL, with everything it reads made."""
        template = _template(_macros() + "\n" + _files()[name].read_text())
        return template.render(ref=self.ref, var=self.var, config=lambda **_: "")

    def make(self, name: str) -> str:
        """Makes the model once, and what it reads before it. Returns its name."""
        if name in self.made:
            return name
        if name in self._making:
            raise ValueError(f"{name} reads itself: {' > '.join([*self._making, name])}")
        self._making.append(name)
        try:
            self.con.execute(f"create or replace temp table {name} as {self.sql(name)}")
        finally:
            self._making.pop()
        self.made.add(name)
        return name

    def again(self, *names: str) -> None:
        """These are made anew when next asked for: something they read has changed."""
        self.made.difference_update(names)
