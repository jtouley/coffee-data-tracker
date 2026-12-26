#!/usr/bin/env python3
"""The entity-relationship diagrams (docs/ERD.md, docs/ERD-internal.md): dbterd's Mermaid drawing of a dbt build's
manifest.json and catalog.json, with the keys, the nested structs and the prose this script adds.

    make erd                                                  # the fixture build, then --write (the usual way)
    uv run python scripts/erd.py --write --artifacts DIR      # from a build's target dir (manifest + catalog)
    uv run python scripts/erd.py --check --artifacts DIR      # exit 1 if either committed file differs

The drift check runs in the smoke dbt test (tests/test_smoke_dbt.py, so `make smoke`, `make check-dbt` and CI's
smoke (dbt) part): after the fixture build it runs `dbt docs generate`, then compares both files with this script's
output over that target dir. `make erd` runs the same test with ERD_WRITE=1, which writes the files instead.

What dbterd gives (pinned in pyproject.toml): the entities a selection names, every column of the relation dbt
built with its type (catalog.json), and an edge for each `relationships` test (manifest.json). What this script
adds, from the dbt properties files and the contracts (contracts/facts.json):
  * keys: PK from a contract's key, a `grain` or `unique_key` test, or the one `unique` column; UK for other unique
    columns; FK on the child column of each of dbterd's edges;
  * each edge's severity and optionality (`|o` when the child column may be null), and the edges to entities
    outside a diagram, which dbterd leaves out;
  * a column whose type is a struct, or a list of structs, as a nested entity of its own, marked nested;
  * in ERD.md, a box of more than TRIM_OVER columns trimmed to its keys, `*_id` columns, nested columns and the
    few in FEATURED, then a `+N more` line; ERD-internal.md shows keys, `*_id` and nested columns only;
  * types spelled as Mermaid tokens (dbterd writes DuckDB's, which Mermaid can't parse when nested);
  * the prose: grains as each description states them ("One row per ..."), derived keys, invariants, the
    declared tests, the `*_id` columns no relationships test covers, and how to read the model.

The hand-written parts name the code they describe, and the generator fails when that code no longer says it: a
derived key's expression must still be in its file and each invariant's test must exist. Output is deterministic:
sorted, no timestamps, no absolute paths.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MODELS = Path("dbt/models")
SEEDS = Path("dbt/seeds")
TESTS = Path("dbt/tests")
FACTS = Path("contracts/facts.json")  # what every contract says, as covenant writes it
ARTIFACTS = Path("dbt/target")
OUT_MAIN = Path("docs/ERD.md")
OUT_INTERNAL = Path("docs/ERD-internal.md")
PACKAGE = "coffeedata"

# docs/ERD.md: the published tables, the marts they come from, and the raw snapshots with their nested variants.
MAIN = (
    "public_coffee",
    "public_roaster",
    "public_price_event",
    "public_market_weekly",
    "dim_coffee",
    "dim_roaster",
    "fct_price_event",
    "fct_shot",
    "dim_equipment",
    "base_snapshots",
)
LAYERS = ("public", "marts", "personal", "ops", "intermediate", "staging", "base", "seeds")

# ERD.md's boxes: one with more columns than this shows its keys, FK and `*_id` columns, nested columns and the
# ones named here, then `+N more`. A name here that the built relation doesn't have fails the generator.
TRIM_OVER = 12
FEATURED = {
    "public_coffee": ("coffee_name", "origin_country", "process", "roast_level", "is_listed", "in_stock",
                      "min_price_usd", "price_per_100g", "first_seen", "last_seen"),
    "dim_coffee": ("title", "origin_country", "process", "roast_level", "is_listed", "in_stock", "min_price_usd",
                   "first_seen", "last_seen"),
    "dim_roaster": ("roaster_name", "state", "country", "platform", "status", "is_chain", "coffees_listed"),
    "fct_shot": ("brewed_at", "rating", "dose_g", "yield_g", "time_s"),
    "dim_equipment": ("kind", "name", "retired"),
    "base_snapshots": ("run_date", "fetched_at", "title", "is_coffee", "payload_hash"),
}  # fmt: skip

# Keys built from other columns: (key, how, [(file, expression)]). The generator fails when an expression is no
# longer in its file, so the sentence can't outlive the code.
DERIVED_KEYS = (
    (
        "coffee_id",
        "`roaster_id || ':' || product_id`: the roaster's normalized domain, a colon, the store's product id. "
        "There is no separate fetch or product table: the roaster is the prefix of every coffee_id.",
        (("dbt/models/staging/stg_snapshots.sql", "s.roaster_id || ':' || s.product_id as coffee_id"),),
    ),
    (
        "variant_id",
        "The store's own variant id; a repeat of an id within one product's `variants` gets `#<i>`, its 0-based "
        "position in the list, so variant ids are unique within a coffee. The generic adapter writes the suffix "
        "at fetch time when a store repeats one SKU across its offers; stg_snapshots adds it to older rows.",
        (
            ("src/coffeedata/adapters/generic.py", 'vid = f"{vid}#{i}"'),
            ("dbt/models/staging/stg_snapshots.sql", "v.variant_id || '#' || (i - 1)"),
        ),
    ),
    (
        "fct_shot.coffee_id",
        "A shot (or its bag) logged against an alias roaster's coffee is rewritten to the canonical roaster's "
        "coffee_id (`canonical_roaster_id || ':' || product_id`), the one dim_coffee keeps.",
        (("dbt/macros/canonical_coffee_id.sql", "a.canonical_roaster_id || ':' || substr("),),
    ),
)

# Integrity invariants beside the diagram: (singular test, what it holds). The test file must exist; its severity is
# read from it. relationships and grain tests are listed from the YAML on top of these.
INVARIANTS = (
    (
        "roaster_aliases_resolve",
        "Every alias roaster (`dim_roaster.roaster_id <> canonical_roaster_id`) points at a roaster that is its own "
        "canonical id, so each store has exactly one roaster_id.",
    ),
    (
        "public_roasters_unique_by_host",
        "One store is one public roaster: no two public roasters share a host key.",
    ),
    (
        "public_tables_have_no_chain",
        "No public table holds a chain's rows (dim_roaster.is_chain).",
    ),
    (
        "public_prices_are_usd",
        "Every public price was stated in USD by the store (checked against stg_snapshots.variants), and no public "
        "roaster is outside the US.",
    ),
    (
        "public_tables_are_one_release",
        "Every row of every public table carries this build's release_build_id and release_run_date (runs when the "
        "build sets build_id and as_of_run).",
    ),
    (
        "public_tables_are_facts_only",
        "No public table has a denylisted column: descriptions, images, store handles and product ids, shot, user, "
        "bag and equipment ids.",
    ),
    (
        "public_tables_invariants",
        "Rules the public tables hold by construction: `first_seen <= last_seen`, a price event's prices differ, a new "
        "event has no previous price, market quantiles in order.",
    ),
    (
        "public_tables_reconcile",
        "Totals stated twice agree, and a public price event's roaster_id is its public_coffee row's.",
    ),
    (
        "public_values_have_open_provenance",
        "Every registry value a public table publishes (a roaster's name, city, state) came from an open source.",
    ),
    (
        "run_is_complete",
        "A run that tried fewer than min_attempted_share of the roasters it should have is not served as a full "
        "week; the test lists the roasters it skipped (runs when the build sets as_of_run).",
    ),
)

# "How to read this model": each claim names the file that makes it true.
HOW_TO_READ = (
    (
        "Snapshot-based.",
        "Each weekly run fetches every roaster's catalog and stores what it listed: one lake `snapshots` row per "
        "fetch batch and product ([raw contract](../contracts/internal/raw.odcs.yaml)). `stg_snapshots` keeps the "
        "fetch that counts for each roaster and week (grain roaster_id, run_date, product_id), and the catalog "
        "marts are derived from those rows; prices, stock and listings over time are differences between consecutive runs "
        "(`fct_price_event`).",
    ),
    (
        "Append-only.",
        "Every pipeline step adds files to the lake and never rewrites another run's "
        "([src/coffeedata/lake.py](../src/coffeedata/lake.py)). The app's shots, bags and equipment are "
        "append-only records too: a correction is a new record and staging keeps the latest "
        "([internal app contract](../contracts/internal/app.odcs.yaml)).",
    ),
    (
        "Variants are nested.",
        "A product's bag sizes are a list of structs inside its snapshot row (`variants`), not a table of their "
        "own; models unnest them where they need one row per bag (`fct_price_event`, then "
        "`public_price_event`).",
    ),
    (
        "One path to the roaster.",
        "A variant is inside its snapshot row and coffee_id embeds roaster_id (see Derived keys), so a bag, its "
        "coffee and its roaster have one path between them, with no separate fetch or price table to disagree. "
        "dim_coffee and fct_price_event keep only canonical roasters (dim_roaster.canonical_roaster_id, held by "
        "`roaster_aliases_resolve`), so one store has one roaster_id.",
    ),
    (
        "USD-only prices in the marts.",
        "The lake keeps each price as the store states it, with its currency; `stg_snapshots` sets a variant's "
        "price_usd only when the price is in USD (is_usd), so dim_coffee, fct_price_event and the public tables "
        "never hold another currency (`public_prices_are_usd`).",
    ),
    (
        "Public tables are filtered copies.",
        "public_* are built from dim_coffee, dim_roaster and fct_price_event (US, not opted out, not a chain, open "
        "provenance, facts only) under the [public contract](../contracts/public-catalog.odcs.yaml); the diagram "
        "draws no edge between a public table and its mart because no relationships test declares one.",
    ),
)

_REF = re.compile(r"""ref\(\s*['"](\w+)['"]\s*\)""")
_SEVERITY = re.compile(r"""severity\s*=\s*['"](\w+)['"]""")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class Edge:
    """One of dbterd's edges: a relationships test from child.child_col to parent.parent_col."""

    child: str
    child_col: str
    parent: str
    parent_col: str


@dataclass
class Column:
    """What the properties files and the contract say about a column: its tests, not its type."""

    name: str
    not_null: bool = False
    unique: bool = False
    fks: list[tuple[str, str, str]] = field(default_factory=list)  # (parent model, parent column, severity)


@dataclass
class Entity:
    name: str
    layer: str
    yaml_path: str = ""
    description: str = ""
    columns: dict[str, Column] = field(default_factory=dict)
    grain: list[str] = field(default_factory=list)
    grain_nullable: list[str] = field(
        default_factory=list
    )  # the unique_key test's `may_be_empty`: key parts that may be null
    grain_severity: str = "error"
    warned: list[Edge] = field(default_factory=list)  # references that only warn, which dbterd doesn't draw
    documented: bool = False

    def col(self, name: str) -> Column:
        if name not in self.columns:
            self.columns[name] = Column(name)
        return self.columns[name]

    @property
    def pk(self) -> list[str]:
        # a warn grain may repeat (e.g. stg_probes), so it is no identity: only an error grain is a key
        grain = self.grain if self.grain_severity == "error" else []
        keys = list(grain)
        if not keys:
            uniques = [c.name for c in self.columns.values() if c.unique]
            if len(uniques) == 1:
                keys = uniques
        return keys


@dataclass
class Table:
    """One entity as dbterd drew it: the built relation's columns, (name, type) in the relation's order."""

    name: str
    columns: list[tuple[str, str]] = field(default_factory=list)
    pk: set[str] = field(default_factory=set)  # dbterd's own PK marks (a contract's primary_key constraint)


def _split_top(s: str) -> list[str]:
    """Split on commas outside parentheses."""
    parts, depth, cur = [], 0, ""
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts


def struct_fields(data_type: str) -> list[tuple[str, str]] | None:
    """The fields of a DuckDB `struct(...)` or `struct(...)[]` type, else None."""
    t = " ".join(data_type.split())
    m = re.fullmatch(r"struct\((.*)\)(\[\])?", t, flags=re.IGNORECASE)
    if not m:
        return None
    out = []
    for part in _split_top(m.group(1)):
        name, _, typ = part.partition(" ")
        out.append((name.strip('"'), typ.strip()))
    return out


def mermaid_type(data_type: str) -> str:
    """A type as a Mermaid attribute-type token: letters, digits and underscores only."""
    t = " ".join(data_type.split()).lower()
    if not t:
        return "untyped"
    if t.startswith("struct("):
        return "struct_list" if t.endswith("[]") else "struct"
    t = t.replace("[]", "_list")
    t = re.sub(r"\([^)]*\)", "", t)
    t = re.sub(r"[^a-z0-9_]+", "_", t).strip("_")
    return t if t and t[0].isalpha() else "untyped"


def _tests(node: dict) -> list:
    return list(node.get("data_tests") or []) + list(node.get("tests") or [])


def _test_name_args(t: object) -> tuple[str, dict]:
    if isinstance(t, str):
        return t, {}
    if isinstance(t, dict) and len(t) == 1:
        name, args = next(iter(t.items()))
        return str(name), args if isinstance(args, dict) else {}
    return "", {}


def _model_layer(path: Path, root: Path) -> str:
    """A model's layer: its first folder under dbt/models/, `unknown` at the root; a folder not in LAYERS fails,
    so a new layer can't drop out of both files unnoticed."""
    parts = path.relative_to(root / MODELS).parts
    if len(parts) == 1:
        return "unknown"
    if parts[0] not in LAYERS:
        raise SystemExit(
            f"erd: {path.relative_to(root).as_posix()} is in dbt/models/{parts[0]}/, not a layer scripts/erd.py "
            f"knows ({', '.join(LAYERS)}); add it to LAYERS"
        )
    return parts[0]


def _layer(name: str, root: Path) -> str:
    for p in sorted((root / MODELS).rglob(f"{name}.*")):
        if p.suffix in (".sql", ".py"):
            return _model_layer(p, root)
    if (root / SEEDS / f"{name}.csv").exists():
        return "seeds"
    return "unknown"


def load(root: Path = ROOT) -> dict[str, Entity]:
    """Every model and seed, with its description, its columns' tests and its keys (types come from the build)."""
    entities: dict[str, Entity] = {}
    for path in sorted((root / MODELS).rglob("*.yml")):
        doc = yaml.safe_load(path.read_text()) or {}
        rel = path.relative_to(root).as_posix()
        for kind in ("models", "seeds"):
            for node in doc.get(kind) or []:
                name = node["name"]
                e = entities.setdefault(name, Entity(name, _layer(name, root)))
                e.documented = True
                e.yaml_path = e.yaml_path or rel
                e.description = e.description or " ".join(str(node.get("description") or "").split())
                for t in _tests(node):
                    tname, args = _test_name_args(t)
                    if tname in ("grain", "unique_key") and not e.grain:
                        a = args.get("arguments") or args
                        e.grain = [str(c) for c in a.get("columns") or []]
                        e.grain_nullable = [str(c) for c in a.get("nullable") or a.get("may_be_empty") or []]
                        e.grain_severity = str((args.get("config") or {}).get("severity") or "error")
                for cnode in node.get("columns") or []:
                    c = e.col(cnode["name"])
                    for con in cnode.get("constraints") or []:
                        if isinstance(con, dict) and con.get("type") == "not_null":
                            c.not_null = True
                    for t in _tests(cnode):
                        tname, args = _test_name_args(t)
                        if tname == "not_null":
                            c.not_null = True
                        elif tname == "unique":
                            c.unique = True
                        elif tname == "relationships":
                            a = args.get("arguments") or args
                            m = _REF.search(str(a.get("to", "")))
                            if m:
                                sev = str((args.get("config") or {}).get("severity") or "error")
                                c.fks.append((m.group(1), str(a.get("field")), sev))
    for path in sorted((root / MODELS).rglob("*")):
        if path.suffix in (".sql", ".py") and path.stem not in entities:
            entities[path.stem] = Entity(path.stem, _model_layer(path, root))
        elif path.suffix in (".sql", ".py"):
            _model_layer(path, root)
    for e in entities.values():
        for g in e.grain:
            if g in e.grain_nullable:
                e.col(g)
            else:
                e.col(g).not_null = True
    _apply_contracts(entities, root)
    return entities


def _apply_contracts(entities: dict[str, Entity], root: Path) -> None:
    """The contracts' keys, required columns and references, for the models they describe. covenant writes those
    models' YAML, with a unique_key or relationships test for a promise that fails a build: one without its test only
    warns (it is an odcs_check there), and dbterd doesn't draw it."""
    for contract in json.loads((root / FACTS).read_text())["contracts"]:
        for table in contract["tables"]:
            if e := entities.get(table["model"]):
                _apply_table(e, table)
                e.yaml_path = contract["path"]


def _apply_table(e: Entity, table: dict) -> None:
    if len(table["key"]) > 1:
        e.grain, e.grain_severity = table["key"], "error" if e.grain else "warn"
    tested = {(c.name, parent, pcol) for c in e.columns.values() for parent, pcol, _ in c.fks}
    for column in table["columns"]:
        c = e.col(column["name"])
        c.not_null, c.unique = column["required"], column["unique"]
        for parent, _, pcol in (to.partition(".") for to in column["references"]):
            if (c.name, parent, pcol) not in tested:
                c.fks.append((parent, pcol, "warn"))
                e.warned.append(Edge(e.name, c.name, parent, pcol))
    e.grain_nullable = [k for k in e.grain if not e.col(k).not_null]


# dbterd ------------------------------------------------------------------------------------------------------------


def unique_ids(artifacts: Path, names: list[str]) -> list[str]:
    """The manifest's unique_id of each model or seed named (what dbterd's `exact:` selection takes)."""
    nodes = json.loads((artifacts / "manifest.json").read_text())["nodes"]
    by_name = {
        n["name"]: uid
        for uid, n in nodes.items()
        if n.get("resource_type") in ("model", "seed") and n.get("package_name") == PACKAGE
    }
    missing = [n for n in names if n not in by_name]
    if missing:
        raise SystemExit(f"erd: not in {artifacts.name}/manifest.json: {', '.join(missing)}")
    return [by_name[n] for n in names]


def run_dbterd(artifacts: Path, names: list[str]) -> str:
    """dbterd's Mermaid ERD of these models and seeds, from manifest.json and catalog.json in `artifacts`."""
    from dbterd.api import DbtErd

    logging.getLogger("dbterd").setLevel(logging.WARNING)  # its INFO lines would go to the check's output
    return DbtErd(
        artifacts_dir=str(artifacts),
        target="mermaid",
        algo="test_relationship",
        resource_type=["model", "seed"],
        entity_name_format="model",
        select=[f"exact:{u}" for u in unique_ids(artifacts, names)],
    ).get_erd()


_DBTERD_TABLE = re.compile(r'"(\w+)"\s*\{')
_DBTERD_COLUMN = re.compile(r"(\S+) (\S+?)( PK)?")
_DBTERD_EDGE = re.compile(r'"(\w+)" [|}o{]{2}--[|}o{]{2} "(\w+)": (\S+)')


def parse_dbterd(text: str) -> tuple[dict[str, Table], list[Edge]]:
    """dbterd's Mermaid as tables and edges. dbterd upper-cases names and writes a type's spaces as `-`; both are
    undone here. A line in any other shape fails, so a change in dbterd's output can't pass unnoticed."""
    tables: dict[str, Table] = {}
    edges: list[Edge] = []
    current: Table | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line == "erDiagram":
            continue
        if current is not None:
            if line == "}":
                current = None
            elif m := _DBTERD_COLUMN.fullmatch(line):
                current.columns.append((m.group(2), m.group(1).replace("-", " ")))
                if m.group(3):
                    current.pk.add(m.group(2))
            else:
                raise SystemExit(f"erd: dbterd wrote a column line scripts/erd.py can't read: {line!r}")
        elif m := _DBTERD_TABLE.fullmatch(line):
            current = tables.setdefault(m.group(1).lower(), Table(m.group(1).lower()))
        elif m := _DBTERD_EDGE.fullmatch(line):
            parent_col, _, child_col = m.group(3).partition("--")
            edges.append(Edge(m.group(1).lower(), child_col or parent_col, m.group(2).lower(), parent_col))
        else:
            raise SystemExit(f"erd: dbterd wrote a line scripts/erd.py can't read: {line!r}")
    return tables, sorted(set(edges), key=lambda e: (e.parent, e.child, e.child_col))


def drawn(
    artifacts: Path, names: list[str], entities: dict[str, Entity]
) -> tuple[dict[str, Table], list[Edge]]:
    tables, edges = parse_dbterd(run_dbterd(artifacts, names))
    missing = [n for n in names if n not in tables]
    if missing:
        raise SystemExit(f"erd: dbterd drew no {', '.join(missing)} (not in catalog.json?)")
    warned = [e for n in names for e in entities[n].warned if e.parent in names]
    return tables, sorted([*edges, *warned], key=lambda e: (e.parent, e.child, e.child_col))


# The diagram --------------------------------------------------------------------------------------------------------


def _nested_name(entity: str, column: str) -> str:
    return f"{entity}__{column}"


def _check_name(name: str) -> str:
    if not _NAME.match(name):
        raise SystemExit(f"erd: {name!r} is not a valid Mermaid identifier")
    return name


def _severity(entities: dict[str, Entity], edge: Edge) -> str:
    e = entities.get(edge.child)
    c = e.columns.get(edge.child_col) if e else None
    for parent, pcol, sev in c.fks if c else []:
        if (parent, pcol) == (edge.parent, edge.parent_col):
            return sev
    raise SystemExit(
        f"erd: dbterd drew {edge.child}.{edge.child_col} -> {edge.parent}.{edge.parent_col}, which no properties "
        "file's relationships test declares; scripts/erd.py reads its severity from there"
    )


def diagram(
    entities: dict[str, Entity],
    tables: dict[str, Table],
    edges: list[Edge],
    names: list[str],
    *,
    keys_only: bool,
) -> tuple[list[str], list[str]]:
    """Mermaid erDiagram lines for these entities (dbterd's columns and edges, with this script's keys, nesting
    and trimming), and the declared edges to entities outside them."""
    shown = set(names)
    lines = ["```mermaid", "erDiagram"]
    rel_lines: list[str] = []
    outside: list[str] = []
    fk_cols = {(e.child, e.child_col) for e in edges if e.child in shown and e.parent in shown}
    drawn_fks = {(e.child, e.child_col, e.parent, e.parent_col) for e in edges}
    for name in names:
        for c in (entities.get(name) or Entity(name, "unknown")).columns.values():
            for parent, pcol, _ in c.fks:
                if parent in shown and (name, c.name, parent, pcol) not in drawn_fks:
                    raise SystemExit(
                        f"erd: {name}.{c.name} -> {parent}.{pcol} is a relationships test dbterd didn't draw "
                        "(its test_relationship algorithm needs 'relationships' in the test's name)"
                    )
    for edge in edges:
        if edge.child in shown and edge.parent in shown:
            sev = _severity(entities, edge)
            child = entities.get(edge.child)
            col = child.columns.get(edge.child_col) if child else None
            left = "||" if col and col.not_null else "|o"
            label = edge.child_col + ("" if sev == "error" else f" ({sev})")
            # a unique child column is one-to-one: exactly one when not null, at most one otherwise
            right = ("||" if col.not_null else "o|") if col and col.unique else "o{"
            rel_lines.append(f'    {edge.parent} {left}--{right} {edge.child} : "{label}"')
    for name in names:
        e = entities.get(name) or Entity(name, "unknown")
        table = tables[name]
        pk = set(e.pk) | table.pk
        for c in e.columns.values():
            for parent, pcol, sev in c.fks:
                if parent not in shown:
                    outside.append(f"`{name}.{c.name}` -> `{parent}.{pcol}` ({sev})")
        featured = FEATURED.get(name, ()) if not keys_only else ()
        built = {c for c, _ in table.columns}
        unknown = [c for c in featured if c not in built]
        if unknown:
            raise SystemExit(f"erd: FEATURED names {', '.join(unknown)}, not a column of the built {name}")
        trim = keys_only or len(table.columns) > TRIM_OVER
        attrs: list[str] = []
        nested: list[tuple[str, list[tuple[str, str]], bool]] = []
        hidden = 0
        for cname, ctype in table.columns:
            meta = e.columns.get(cname)
            unique = bool(meta and meta.unique)
            fk = (name, cname) in fk_cols
            fields = struct_fields(ctype)
            is_key = cname in pk or unique or fk or bool(meta and meta.fks)
            if trim and not (is_key or cname.endswith("_id") or fields or cname in featured):
                hidden += 1
                continue
            flags = [
                f for f, on in (("PK", cname in pk), ("FK", fk), ("UK", unique and cname not in pk)) if on
            ]
            notes = []
            if cname in e.grain_nullable:
                notes.append("nullable")
            if fields:
                notes.append(f"nested: {_nested_name(name, cname)}")
                nested.append((cname, fields, " ".join(ctype.split()).endswith("[]")))
            for parent, pcol, sev in meta.fks if meta and fk else []:
                if parent in shown:
                    notes.append(f"to {parent}.{pcol}" + ("" if sev == "error" else f" ({sev})"))
            attr = f"        {mermaid_type(ctype)} {_check_name(cname)}"
            if flags:
                attr += " " + ", ".join(flags)
            if notes:
                attr += ' "' + "; ".join(notes) + '"'
            attrs.append(attr)
        if hidden and not keys_only:
            attrs.append(f'        more columns "+{hidden} more"')
        # An entity with nothing to show is drawn bare: Mermaid has no empty attribute block.
        lines += [f"    {_check_name(name)} {{", *attrs, "    }"] if attrs else [f"    {_check_name(name)}"]
        for col, fields, many in nested:
            nname = _nested_name(name, col)
            lines.append(f"    {_check_name(nname)} {{")
            for fname, ftype in fields:
                lines.append(f'        {mermaid_type(ftype)} {_check_name(fname)} "nested"')
            lines.append("    }")
            rel_lines.append(f'    {name} ||--{"o{" if many else "||"} {nname} : "nested in {col}"')
    lines += sorted(rel_lines)
    lines.append("```")
    return lines, sorted(outside)


# The prose ----------------------------------------------------------------------------------------------------------


def _first_sentence_with(desc: str, pattern: str) -> str:
    for sentence in re.split(r"(?<=\.)\s+", desc):
        if re.search(pattern, sentence, flags=re.IGNORECASE):
            return sentence.rstrip(".") + "."
    return ""


def grain_text(e: Entity) -> str:
    g = _first_sentence_with(e.description, r"\bone row (per|for)\b")
    return g or "Not stated in the model's description."


def key_text(e: Entity) -> str:
    parts = []
    if e.grain:
        warn = "" if e.grain_severity == "error" else f" ({e.grain_severity}, not a key)"
        parts.append(f"grain test{warn}: " + ", ".join(e.grain))
        if e.grain_nullable:
            parts.append("nullable: " + ", ".join(e.grain_nullable))
    uniques = sorted(c.name for c in e.columns.values() if c.unique and e.grain != [c.name])
    if uniques:
        parts.append("unique: " + ", ".join(uniques))
    return "; ".join(parts) or "none tested"


def missing_relationships(
    entities: dict[str, Entity], tables: dict[str, Table], names: list[str]
) -> list[tuple[str, str, bool]]:
    """(entity, column, in its key) for each built *_id column with no relationships test that isn't the entity's
    own single-column key."""
    out = []
    for name in names:
        e = entities.get(name) or Entity(name, "unknown")
        pk = e.pk
        for cname, _ in tables[name].columns:
            meta = e.columns.get(cname)
            if not cname.endswith("_id") or (meta and meta.fks) or pk == [cname]:
                continue
            out.append((name, cname, cname in pk))
    return sorted(out)


def _md(s: str) -> str:
    """Text safe in a Markdown table cell: pipes escaped (GitHub needs it inside code spans too), and angle brackets
    outside code spans not read as HTML."""
    parts = s.replace("|", "\\|").split("`")
    return "`".join(p if i % 2 else p.replace("<", "&lt;").replace(">", "&gt;") for i, p in enumerate(parts))


def _link(path: str) -> str:
    return f"[{path}](../{path})"


def _test_severity(root: Path, name: str) -> str:
    path = root / TESTS / f"{name}.sql"
    if not path.exists():
        raise SystemExit(
            f"erd: invariant test {path.relative_to(root)} does not exist; update scripts/erd.py"
        )
    return _config_severity(path.read_text())


def _config_severity(sql: str) -> str:
    """The severity a `config(...)` call sets, reading to its matching parenthesis (nested calls included)."""
    for start in (m.end() for m in re.finditer(r"\bconfig\(", sql)):
        depth, end = 1, start
        while end < len(sql) and depth:
            depth += {"(": 1, ")": -1}.get(sql[end], 0)
            end += 1
        m = _SEVERITY.search(sql[start:end])
        if m:
            return m.group(1)
    return "error"


def _check_derived(root: Path) -> None:
    for _key, _text, where in DERIVED_KEYS:
        for path, needle in where:
            if needle not in (root / path).read_text():
                raise SystemExit(
                    f"erd: {path} no longer contains {needle!r}; update DERIVED_KEYS in scripts/erd.py"
                )


def _entity_table(entities: dict[str, Entity], tables: dict[str, Table], names: list[str]) -> list[str]:
    lines = [
        "| Entity | Layer | Columns | Grain (as its description states it) | Key (as tested) | Declared in |",
        "|---|---|---|---|---|---|",
    ]
    for n in names:
        e = entities.get(n) or Entity(n, "unknown")
        where = _link(e.yaml_path) if e.yaml_path else "not documented in YAML"
        lines.append(
            f"| `{n}` | {e.layer} | {len(tables[n].columns)} | {_md(grain_text(e))} | {_md(key_text(e))} | {where} |"
        )
    return lines


def _declared_tests(entities: dict[str, Entity], names: list[str]) -> list[str]:
    rows = []
    for n in names:
        e = entities[n]
        if e.grain:
            rows.append(
                f"| `{n}` has one row per ({', '.join(e.grain)}) | `unique_key` | {e.grain_severity} | {_link(e.yaml_path)} |"
            )
        for c in e.columns.values():
            for parent, pcol, sev in c.fks:
                rows.append(
                    f"| `{n}.{c.name}` is a `{parent}.{pcol}` | `relationships` | {sev} | {_link(e.yaml_path)} |"
                )
    return sorted(rows)


def _missing_lines(entities: dict[str, Entity], tables: dict[str, Table], names: list[str]) -> list[str]:
    miss = missing_relationships(entities, tables, names)
    if not miss:
        return ["Every built `*_id` column has a relationships test."]
    lines = ["| Column | Part of the entity's key |", "|---|---|"]
    lines += [f"| `{e}.{c}` | {'yes' if k else 'no'} |" for e, c, k in miss]
    return lines


def render_main(
    entities: dict[str, Entity], tables: dict[str, Table], edges: list[Edge], root: Path = ROOT
) -> str:
    for n in MAIN:
        if n not in entities:
            raise SystemExit(f"erd: model {n} no longer exists; update MAIN in scripts/erd.py")
    _check_derived(root)
    names = list(MAIN)
    dia, outside = diagram(entities, tables, edges, names, keys_only=False)
    out = [
        "# Entity-relationship diagram",
        "",
        "<!-- GENERATED by scripts/erd.py with dbterd, from the fixture build's dbt manifest and catalog: do not edit. -->",
        "<!-- Run `make erd`; the smoke dbt test (make smoke, make check-dbt, CI's smoke (dbt) part) fails while it is stale. -->",
        "",
        "The public tables, the marts they are built from, and the raw snapshots with their nested variants. The",
        "staging, intermediate and other models are in [ERD-internal.md](ERD-internal.md); lineage (which model",
        "reads which) is dbt's DAG (`dbt docs`), not this diagram.",
        "",
        "Drawn by [dbterd](https://github.com/datnguye/dbterd) from the manifest and catalog of the fixture build",
        "(the recorded storefronts, built as a weekly run): each box's columns and types are the relation dbt built,",
        "and an edge is a `relationships` test, so a join without one isn't drawn and is listed below instead.",
        "scripts/erd.py adds the keys (PK: a contract's key, a `unique_key` test or the one `unique` column), the",
        "references a contract only warns of, each edge's severity and optionality, and the nested structs; a",
        "`nested` entity is a struct inside its parent's row, not a table. A box of more than",
        f"{TRIM_OVER} columns shows its keys, `*_id` and nested columns and a few others, then `+N more`; the",
        "Entities table has the full count.",
        "",
        "Every table here has a contract that dbt enforces: the public tables the",
        "[public contract](../contracts/public-catalog.odcs.yaml), the marts those of",
        "[contracts/models/](../contracts/models/), and the base models the internal raw contracts.",
        "",
        "`public_market_weekly` has no edge by design: it is an aggregate per origin × process, with no coffee or",
        "roaster key to join on.",
        "",
        *dia,
        "",
        "## Entities",
        "",
        *_entity_table(entities, tables, names),
        "",
        "## Derived keys",
        "",
        "Checked against the code: the generator fails if an expression is no longer in its file.",
        "",
        "| Key | How it is made | Where |",
        "|---|---|---|",
        *[f"| `{k}` | {_md(t)} | {', '.join(_link(p) for p, _ in where)} |" for k, t, where in DERIVED_KEYS],
        "",
        "## Invariants",
        "",
        "The integrity rules the diagram relies on, each with the dbt test that enforces it. A warn test reports",
        "and never fails the build.",
        "",
        "| Invariant | Test | Severity |",
        "|---|---|---|",
        *[
            f"| {_md(text)} | [`{t}`](../{TESTS.as_posix()}/{t}.sql) | {_test_severity(root, t)} |"
            for t, text in INVARIANTS
        ],
        "",
        "Declared on the models in this diagram:",
        "",
        "| Invariant | Test | Severity | Declared in |",
        "|---|---|---|---|",
        *_declared_tests(entities, names),
        "",
        "## `*_id` columns without a relationships test",
        "",
        "The built `*_id` columns of the entities above with no `relationships` test (an entity's own single-column",
        "key is left out). Each is a join the diagram can't draw: one a test could cover, or one that names a",
        "nested or external value (a variant, a build, a user).",
        "",
        *_missing_lines(entities, tables, names),
        "",
    ]
    if outside:
        out += ["Edges to entities outside this diagram:", "", *[f"- {o}" for o in outside], ""]
    out += ["## How to read this model", ""]
    out += [f"- **{head}** {body}" for head, body in HOW_TO_READ]
    return "\n".join(out) + "\n"


def internal_layers(entities: dict[str, Entity]) -> list[tuple[str, list[str]]]:
    rest = [n for n in sorted(entities) if n not in MAIN]
    layers = [(layer, [n for n in rest if entities[n].layer == layer]) for layer in (*LAYERS, "unknown")]
    return [(layer, names) for layer, names in layers if names]


def render_internal(
    entities: dict[str, Entity], drawings: dict[str, tuple[dict[str, Table], list[Edge]]]
) -> str:
    out = [
        "# Entity-relationship diagram: internal models",
        "",
        "<!-- GENERATED by scripts/erd.py with dbterd, from the fixture build's dbt manifest and catalog: do not edit. Run `make erd`. -->",
        "",
        "Every dbt model and seed not in [ERD.md](ERD.md), by layer, drawn by dbterd as ERD.md is. Each box shows",
        "only its keys, its `*_id` columns and its nested structs, with the built types; its layer's table gives",
        "the full column count. Edges are `relationships` tests, as in ERD.md; a layer with none has no edges.",
        "",
    ]
    for layer, names in internal_layers(entities):
        tables, edges = drawings[layer]
        dia, outside = diagram(entities, tables, edges, names, keys_only=True)
        out += [f"## {layer}", "", *dia, "", *_entity_table(entities, tables, names), ""]
        if outside:
            out += ["Edges to entities in other layers:", "", *[f"- {o}" for o in outside], ""]
        out += [
            "`*_id` columns without a relationships test:",
            "",
            *_missing_lines(entities, tables, names),
            "",
        ]
    return "\n".join(out).rstrip("\n") + "\n"


def generate(root: Path = ROOT, artifacts: Path | None = None) -> dict[Path, str]:
    """Both files, from the dbt artifacts in `artifacts` (manifest.json and catalog.json; default dbt/target)."""
    artifacts = artifacts or root / ARTIFACTS
    for f in ("manifest.json", "catalog.json"):
        if not (artifacts / f).exists():
            raise SystemExit(
                f"erd: no {f} in {artifacts}; run `make erd` (a fixture build, then dbt docs generate)"
            )
    entities = load(root)
    tables, edges = drawn(artifacts, list(MAIN), entities)
    drawings = {layer: drawn(artifacts, names, entities) for layer, names in internal_layers(entities)}
    return {
        OUT_MAIN: render_main(entities, tables, edges, root),
        OUT_INTERNAL: render_internal(entities, drawings),
    }


def stale(root: Path, artifacts: Path, *, write: bool) -> list[str]:
    """The committed files that differ from a fresh generation; with write, they are rewritten (and none is)."""
    out = []
    for rel, text in generate(root, artifacts).items():
        path = root / rel
        if path.exists() and path.read_text() == text:
            continue
        if write:
            path.write_text(text)
            print(f"wrote {rel}")
        else:
            out.append(rel.as_posix())
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="write docs/ERD.md and docs/ERD-internal.md")
    mode.add_argument("--check", action="store_true", help="exit 1 if a committed file is stale")
    ap.add_argument(
        "--artifacts",
        type=Path,
        default=ROOT / ARTIFACTS,
        help="a dbt target dir with manifest.json and catalog.json",
    )
    args = ap.parse_args(argv)
    out = stale(ROOT, args.artifacts, write=args.write)
    if out:
        print(f"erd: {', '.join(out)} out of date; run `make erd`", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
