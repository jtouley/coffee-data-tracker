"""The build's own SQL outside a build: a model's file under dbt/models, and those it reads, run as they stand.

The crawl needs a few of the answers the build works out (which roasters are open to it, which ids are one store)
before any build has run. It takes them from the same files, so a rule has one text. Only plain models can run here:
Jinja with `ref`, `var`, `config` and the repository's own macros; not `run_query`, a test or a Python model.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
DBT = ROOT / "dbt"
# The macro files a model run here may call. Plain SQL: none reads the graph or the database. covenant's is what a
# contract's `$setting` becomes: the project's variable, held to its type.
MACROS = ("roaster_alias", "clean_city", "sql_strings", "covenant/setting")


def _literal(v: str | Path) -> str:
    return "'" + str(v).replace("'", "''") + "'"


@functools.cache
def _macros() -> str:
    return "\n".join((DBT / "macros" / f"{m}.sql").read_text() for m in MACROS)


@functools.cache
def _files() -> dict[str, Path]:
    return {p.stem: p for p in (DBT / "models").rglob("*.sql")}


@functools.cache
def project_vars() -> dict[str, Any]:
    """The vars dbt/dbt_project.yml sets: what the build uses where it is told nothing else."""
    return yaml.safe_load((DBT / "dbt_project.yml").read_text())["vars"]


def macros():
    """The macros of MACROS as a jinja2 module: `macros().host_key("host")` is their SQL."""
    return _environment().from_string(_macros()).module


def _environment():
    import jinja2

    return jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False)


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
        seed = DBT / "seeds" / f"{name}.csv"
        if not seed.exists():
            raise ValueError(f"dbt has no SQL model and no seed called {name}")
        return f"read_csv({_literal(seed)}, header = true)"

    def sql(self, name: str) -> str:
        """The model's SQL, with everything it reads made."""
        template = _environment().from_string(_macros() + "\n" + _files()[name].read_text())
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
