#!/usr/bin/env python3
"""The entity-relationship diagrams (docs/ERD.md, docs/ERD-internal.md), generated from the dbt YAML and the contracts.

    uv run python scripts/erd.py --write   # write both files (`make erd`; `make contracts` runs it too)
    uv run python scripts/erd.py --check   # exit 1 if either committed file differs from a fresh generation

Inputs, read as files (no dbt parse, no profile, no build): every dbt properties file under dbt/models/ (models and
seeds: descriptions, columns, data_type, data_tests), the public ODCS contract (contracts/public-catalog.odcs.yaml:
primary keys, required columns, types) and the singular tests in dbt/tests/. dbt's manifest holds the same columns
and tests as those files, so reading them directly gives the same diagram without `dbt parse`.

What is drawn, and from where:
  * an edge only for a declared `relationships` test (child column -> parent column), plus a nested struct's
    containment; nothing is inferred from column names, so a join without a test has no edge and is listed instead;
  * keys: PK from a `grain` test, the contract's primaryKey, or the one `unique` column; UK for other unique columns;
  * a column whose data_type is a struct, or a list of structs, as a nested entity of its own, marked nested;
  * a column's type from its YAML data_type, else the contract's physicalType, else `untyped`;
  * each entity's grain as its own description states it ("One row per ..."), or "not stated" when it doesn't.

The hand-written parts (derived keys, invariants, how to read the model) name the code they describe, and the
generator fails when that code no longer says it: a derived key's expression must still be in its file and each
invariant's test must exist. Output is deterministic: sorted, no timestamps, no absolute paths.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MODELS = Path("dbt/models")
SEEDS = Path("dbt/seeds")
TESTS = Path("dbt/tests")
PUBLIC_CONTRACT = Path("contracts/public-catalog.odcs.yaml")
OUT_MAIN = Path("docs/ERD.md")
OUT_INTERNAL = Path("docs/ERD-internal.md")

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
LAYERS = ("public", "marts", "intermediate", "staging", "base", "seeds")

# Keys built from other columns. Each names the file whose expression makes it; the generator fails when the
# expression is no longer there, so the sentence can't outlive the code.
DERIVED_KEYS = (
    (
        "coffee_id",
        "`roaster_id || ':' || product_id`: the roaster's normalized domain, a colon, the store's product id. "
        "There is no separate fetch or product table: the roaster is the prefix of every coffee_id.",
        "dbt/models/staging/stg_snapshots.sql",
        "s.roaster_id || ':' || s.product_id as coffee_id",
    ),
    (
        "variant_id",
        "The store's own variant id; a repeat of an id within one product's `variants` gets `#<i>`, its 0-based "
        "position in the list, so variant ids are unique within a coffee (stg_snapshots for older rows, the "
        "generic adapter at fetch time).",
        "dbt/models/staging/stg_snapshots.sql",
        "v.variant_id || '#' || (i - 1)",
    ),
    (
        "variant_id",
        "The same `#<i>` suffix, written by the generic adapter when a store repeats one SKU across its offers.",
        "src/coffeedata/adapters/generic.py",
        'vid = f"{vid}#{i}"',
    ),
    (
        "fct_shot.coffee_id",
        "A shot (or its bag) logged against an alias roaster's coffee is rewritten to the canonical roaster's "
        "coffee_id (`canonical_roaster_id || ':' || product_id`), the one dim_coffee keeps.",
        "dbt/macros/canonical_coffee_id.sql",
        "a.canonical_roaster_id || ':' || substr(",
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


@dataclass
class Column:
    name: str
    type: str = ""
    description: str = ""
    not_null: bool = False
    unique: bool = False
    fks: list[tuple[str, str, str]] = field(default_factory=list)  # (parent model, parent column, severity)
    nested: list[tuple[str, str]] | None = None  # a struct's fields: (name, type)
    nested_list: bool = False  # a list of structs (one-to-many), not a single struct (one-to-one)
    declared: bool = True  # listed in the YAML, not only in a grain test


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
    )  # the grain test's `nullable`: key parts that may be null
    grain_severity: str = "error"
    contract_pk: list[str] = field(default_factory=list)
    documented: bool = False

    def col(self, name: str) -> Column:
        if name not in self.columns:
            self.columns[name] = Column(name, declared=False)
        return self.columns[name]

    @property
    def pk(self) -> list[str]:
        keys = list(dict.fromkeys(self.grain + self.contract_pk))
        if not keys:
            uniques = [c.name for c in self.columns.values() if c.unique]
            if len(uniques) == 1:
                keys = uniques
        return keys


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
    """Every model and seed, with its declared columns, tests and contract keys."""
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
                    if tname == "grain" and not e.grain:
                        a = args.get("arguments") or args
                        e.grain = [str(c) for c in a.get("columns") or []]
                        e.grain_nullable = [str(c) for c in a.get("nullable") or []]
                        e.grain_severity = str((args.get("config") or {}).get("severity") or "error")
                for cnode in node.get("columns") or []:
                    c = e.col(cnode["name"])
                    c.declared = True
                    c.description = c.description or " ".join(str(cnode.get("description") or "").split())
                    dt = str(cnode.get("data_type") or "")
                    if dt:
                        c.type = dt
                        c.nested = struct_fields(dt)
                        c.nested_list = c.nested is not None and " ".join(dt.split()).endswith("[]")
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
    _apply_contract(entities, root)
    return entities


def _apply_contract(entities: dict[str, Entity], root: Path) -> None:
    contract = yaml.safe_load((root / PUBLIC_CONTRACT).read_text())
    for obj in contract.get("schema") or []:
        e = entities.get(obj["name"])
        if e is None:
            continue
        pk = []
        for prop in obj.get("properties") or []:
            c = e.col(prop["name"])
            c.type = c.type or str(prop.get("physicalType") or "")
            if prop.get("required"):
                c.not_null = True
            if prop.get("unique"):
                c.unique = True
            if prop.get("primaryKey"):
                pk.append((int(prop.get("primaryKeyPosition") or 0), prop["name"]))
        e.contract_pk = [n for _, n in sorted(pk)]


def _nested_name(entity: str, column: str) -> str:
    return f"{entity}__{column}"


def _check_name(name: str) -> str:
    if not _NAME.match(name):
        raise SystemExit(f"erd: {name!r} is not a valid Mermaid identifier")
    return name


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
        parts.append("grain test: " + ", ".join(e.grain))
        if e.grain_nullable:
            parts.append("nullable: " + ", ".join(e.grain_nullable))
    if e.contract_pk:
        parts.append("contract primaryKey: " + ", ".join(e.contract_pk))
    uniques = sorted(c.name for c in e.columns.values() if c.unique)
    if uniques:
        parts.append("unique: " + ", ".join(uniques))
    return "; ".join(parts) or "none tested"


def diagram(entities: dict[str, Entity], names: list[str], *, keys_only: bool) -> tuple[list[str], list[str]]:
    """Mermaid erDiagram lines for these entities, and edges to entities outside them."""
    shown = set(names)
    lines = ["```mermaid", "erDiagram"]
    rel_lines: list[str] = []
    outside: list[str] = []
    for name in names:
        e = entities[name]
        pk = set(e.pk)
        attrs: list[str] = []
        nested: list[tuple[str, list[tuple[str, str]]]] = []
        lists = {c.name for c in e.columns.values() if c.nested_list}
        for c in e.columns.values():
            is_key = c.name in pk or c.unique or bool(c.fks)
            if keys_only and not (is_key or c.name.endswith("_id") or c.nested):
                continue
            flags = [
                f
                for f, on in (
                    ("PK", c.name in pk),
                    ("FK", bool(c.fks)),
                    ("UK", c.unique and c.name not in pk),
                )
                if on
            ]
            notes = []
            if c.name in e.grain_nullable:
                notes.append("nullable")
            if c.nested:
                notes.append(f"nested: {_nested_name(name, c.name)}")
                nested.append((c.name, c.nested))
            for parent, pcol, sev in c.fks:
                notes.append(f"to {parent}.{pcol}" + ("" if sev == "error" else f" ({sev})"))
            attr = f"        {mermaid_type(c.type)} {_check_name(c.name)}"
            if flags:
                attr += " " + ", ".join(flags)
            if notes:
                attr += ' "' + "; ".join(notes) + '"'
            attrs.append(attr)
            for parent, pcol, sev in c.fks:
                label = c.name + ("" if sev == "error" else f" ({sev})")
                left = "||" if c.not_null else "|o"
                if parent in shown:
                    rel_lines.append(f'    {parent} {left}--o{{ {name} : "{label}"')
                else:
                    outside.append(f"`{name}.{c.name}` -> `{parent}.{pcol}` ({sev})")
        # An entity with nothing to show is drawn bare: Mermaid has no empty attribute block.
        lines += [f"    {_check_name(name)} {{", *attrs, "    }"] if attrs else [f"    {_check_name(name)}"]
        for col, fields in nested:
            nname = _nested_name(name, col)
            lines.append(f"    {_check_name(nname)} {{")
            for fname, ftype in fields:
                lines.append(f'        {mermaid_type(ftype)} {_check_name(fname)} "nested"')
            lines.append("    }")
            many = "o{" if col in lists else "||"
            rel_lines.append(f'    {name} ||--{many} {nname} : "nested in {col}"')
    lines += sorted(rel_lines)
    lines.append("```")
    return lines, sorted(outside)


def missing_relationships(entities: dict[str, Entity], names: list[str]) -> list[tuple[str, str, bool]]:
    """(entity, column, in its key) for each declared *_id column with no relationships test that isn't the
    entity's own single-column key."""
    out = []
    for name in names:
        e = entities[name]
        pk = e.pk
        for c in e.columns.values():
            if not c.name.endswith("_id") or c.fks:
                continue
            if pk == [c.name]:
                continue
            out.append((name, c.name, c.name in pk))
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
    for _key, _text, path, needle in DERIVED_KEYS:
        if needle not in (root / path).read_text():
            raise SystemExit(
                f"erd: {path} no longer contains {needle!r}; update DERIVED_KEYS in scripts/erd.py"
            )


def _entity_table(entities: dict[str, Entity], names: list[str]) -> list[str]:
    lines = [
        "| Entity | Layer | Grain (as its description states it) | Key (as tested) | Declared in |",
        "|---|---|---|---|---|",
    ]
    for n in names:
        e = entities[n]
        where = _link(e.yaml_path) if e.yaml_path else "not documented in YAML"
        lines.append(f"| `{n}` | {e.layer} | {_md(grain_text(e))} | {_md(key_text(e))} | {where} |")
    return lines


def _declared_tests(entities: dict[str, Entity], names: list[str]) -> list[str]:
    rows = []
    for n in names:
        e = entities[n]
        if e.grain:
            rows.append(
                f"| `{n}` has one row per ({', '.join(e.grain)}) | `grain` | {e.grain_severity} | {_link(e.yaml_path)} |"
            )
        for c in e.columns.values():
            for parent, pcol, sev in c.fks:
                rows.append(
                    f"| `{n}.{c.name}` is a `{parent}.{pcol}` | `relationships` | {sev} | {_link(e.yaml_path)} |"
                )
    return sorted(rows)


def _missing_lines(entities: dict[str, Entity], names: list[str]) -> list[str]:
    miss = missing_relationships(entities, names)
    if not miss:
        return ["Every declared `*_id` column has a relationships test."]
    lines = ["| Column | Part of the entity's key |", "|---|---|"]
    lines += [f"| `{e}.{c}` | {'yes' if k else 'no'} |" for e, c, k in miss]
    return lines


def render_main(entities: dict[str, Entity], root: Path = ROOT) -> str:
    for n in MAIN:
        if n not in entities:
            raise SystemExit(f"erd: model {n} no longer exists; update MAIN in scripts/erd.py")
    _check_derived(root)
    names = list(MAIN)
    dia, outside = diagram(entities, names, keys_only=False)
    out = [
        "# Entity-relationship diagram",
        "",
        "<!-- GENERATED by scripts/erd.py from the dbt YAML and contracts/public-catalog.odcs.yaml: do not edit. -->",
        "<!-- Run `make erd` (or `make contracts`); the pre-commit hook and CI's lint job fail while it is stale. -->",
        "",
        "The public tables, the marts they are built from, and the raw snapshots with their nested variants. The",
        "staging, intermediate and other models are in [ERD-internal.md](ERD-internal.md); lineage (which model",
        "reads which) is dbt's DAG (`dbt docs`), not this diagram.",
        "",
        "Read it as declared, not inferred: an edge is a `relationships` test, a PK is a `grain` test, a contract",
        "primaryKey or the one `unique` column, and a column appears only if a properties file (or the contract)",
        "declares it, so a model whose YAML lists few columns shows few. `untyped`: the YAML gives no data_type",
        "(the model has no enforced contract). A `nested` entity is a struct inside its parent's row, not a table.",
        "",
        *dia,
        "",
        "## Entities",
        "",
        *_entity_table(entities, names),
        "",
        "## Derived keys",
        "",
        "Checked against the code: `make erd` fails if the expression is no longer in the file.",
        "",
        "| Key | How it is made | Where |",
        "|---|---|---|",
        *[f"| `{k}` | {_md(t)} | {_link(p)} |" for k, t, p, _ in DERIVED_KEYS],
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
        "Declared `*_id` columns of the entities above with no `relationships` test (an entity's own single-column",
        "key is left out). Each is a join the diagram can't draw: one a test could cover, or one that names a",
        "nested or external value (a variant, a build, a user).",
        "",
        *_missing_lines(entities, names),
        "",
    ]
    if outside:
        out += ["Edges to entities outside this diagram:", "", *[f"- {o}" for o in outside], ""]
    out += ["## How to read this model", ""]
    out += [f"- **{head}** {body}" for head, body in HOW_TO_READ]
    return "\n".join(out) + "\n"


def render_internal(entities: dict[str, Entity]) -> str:
    rest = [n for n in sorted(entities) if n not in MAIN]
    out = [
        "# Entity-relationship diagram: internal models",
        "",
        "<!-- GENERATED by scripts/erd.py from the dbt YAML: do not edit. Run `make erd`. -->",
        "",
        "Every dbt model and seed not in [ERD.md](ERD.md), by layer. Each box shows only its keys, its `*_id`",
        "columns and its nested structs; the full column list is in the properties file named in its layer's",
        "table. Edges are `relationships` tests, as in ERD.md; a layer with none has no edges.",
        "",
    ]
    for layer in (*LAYERS, "unknown"):
        names = [n for n in rest if entities[n].layer == layer]
        if not names:
            continue
        dia, outside = diagram(entities, names, keys_only=True)
        out += [f"## {layer}", "", *dia, "", *_entity_table(entities, names), ""]
        if outside:
            out += ["Edges to entities in other layers:", "", *[f"- {o}" for o in outside], ""]
        out += ["`*_id` columns without a relationships test:", "", *_missing_lines(entities, names), ""]
    return "\n".join(out).rstrip("\n") + "\n"


def generate(root: Path = ROOT) -> dict[Path, str]:
    entities = load(root)
    return {OUT_MAIN: render_main(entities, root), OUT_INTERNAL: render_internal(entities)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="write docs/ERD.md and docs/ERD-internal.md")
    mode.add_argument("--check", action="store_true", help="exit 1 if a committed file is stale")
    args = ap.parse_args(argv)
    stale = []
    for rel, text in generate(ROOT).items():
        path = ROOT / rel
        if path.exists() and path.read_text() == text:
            continue
        if args.write:
            path.write_text(text)
            print(f"wrote {rel}")
        else:
            stale.append(rel.as_posix())
    if stale:
        print(f"erd: {', '.join(stale)} out of date; run `make erd`", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
