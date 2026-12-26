"""scripts/erd.py: dbterd's Mermaid (columns, types, relationships edges from a build's manifest and catalog) read
back, with the keys, severities, nested structs, trimming and prose this script adds from the dbt YAML and the
contracts. The committed docs/ERD*.md are checked against the fixture build in tests/test_smoke_dbt.py."""

import importlib.util
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("erd", ROOT / "scripts" / "erd.py")
assert _spec and _spec.loader
erd = importlib.util.module_from_spec(_spec)
sys.modules["erd"] = erd
_spec.loader.exec_module(erd)

_SCHEMA = """\
version: 2
models:
  - name: parent
    description: One row per parent. More words.
    columns:
      - name: parent_id
        data_tests: [unique, not_null]
  - name: child
    description: Every child, with no grain sentence.
    data_tests:
      - unique_key:
          arguments: {columns: [child_id, line]}
    columns:
      - name: child_id
      - name: parent_id
        data_tests:
          - not_null
          - relationships:
              arguments: {to: ref('parent'), field: parent_id}
      - name: other_id
        description: Joins to parent by name only, with no test.
"""

# What contracts/facts.json says of a contracted model.
_FACTS = {
    "contracts": [
        {
            "path": "contracts/models/marts.odcs.yaml",
            "tables": [
                {
                    "model": "parent",
                    "key": ["parent_id"],
                    "only_warns": [],
                    "columns": [
                        {
                            "name": "parent_id",
                            "required": True,
                            "unique": True,
                            "references": [],
                            "only_warns": [],
                        }
                    ],
                }
            ],
        }
    ]
}

# What dbterd 1.35's mermaid target writes for these two models: upper-case names, a type's spaces as `-`, and an
# edge `"CHILD" }|--|| "PARENT": <parent column>[--<child column>]`.
_DBTERD = """\
erDiagram
  "CHILD" {
    varchar child_id
    integer line
    varchar parent_id
    varchar other_id
    struct(item_id-varchar,-qty-integer)[] items
    timestamp-with-time-zone made_at
  }
  "PARENT" {
    varchar parent_id
    varchar name
  }
  "CHILD" }|--|| "PARENT": parent_id
"""


@pytest.fixture
def tiny(tmp_path: Path) -> Path:
    (tmp_path / "dbt/models/marts").mkdir(parents=True)
    (tmp_path / "dbt/models/marts/_m.yml").write_text(_SCHEMA)
    for m in ("parent", "child"):
        (tmp_path / f"dbt/models/marts/{m}.sql").write_text("select 1\n")
    (tmp_path / "dbt/seeds").mkdir(parents=True)
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts/facts.json").write_text(json.dumps(_FACTS))
    return tmp_path


def _render(root: Path, drawing: str = _DBTERD, *, keys_only: bool = False) -> list[str]:
    tables, edges = erd.parse_dbterd(drawing)
    lines, _ = erd.diagram(erd.load(root), tables, edges, ["child", "parent"], keys_only=keys_only)
    return lines


def test_dbterds_mermaid_is_read_back() -> None:
    tables, edges = erd.parse_dbterd(_DBTERD)
    assert list(tables) == ["child", "parent"]
    assert tables["child"].columns[4] == ("items", "struct(item_id varchar, qty integer)[]")
    assert tables["child"].columns[5] == ("made_at", "timestamp with time zone")
    assert edges == [erd.Edge("child", "parent_id", "parent", "parent_id")]
    # A renamed join: dbterd writes the parent's column, then the child's.
    _, [edge] = erd.parse_dbterd('erDiagram\n  "A" }|--|| "B": b_key--a_ref\n')
    assert edge == erd.Edge("a", "a_ref", "b", "b_key")


def test_an_unknown_dbterd_line_fails() -> None:
    with pytest.raises(SystemExit, match="can't read"):
        erd.parse_dbterd('erDiagram\n  "A" {\n    varchar a b c\n  }\n')
    with pytest.raises(SystemExit, match="can't read"):
        erd.parse_dbterd("erDiagram\n  A ->> B\n")


def test_edges_are_dbterds_with_the_yamls_severity(tiny: Path) -> None:
    edges = [ln.strip() for ln in _render(tiny) if "--" in ln]
    # dbterd's one edge and the nested struct; other_id, though named like a key of parent, has none.
    assert edges == ['child ||--o{ child__items : "nested in items"', 'parent ||--o{ child : "parent_id"']


def test_an_edge_no_yaml_declares_fails(tiny: Path) -> None:
    with pytest.raises(SystemExit, match="no properties file"):
        _render(tiny, _DBTERD + '  "CHILD" }|--|| "PARENT": parent_id--other_id\n')


def test_keys_built_types_and_nested_struct(tiny: Path) -> None:
    text = "\n".join(_render(tiny))
    assert (
        "varchar child_id PK" in text and "integer line PK" in text
    )  # the unique_key test's columns, built types
    assert 'varchar parent_id FK "to parent.parent_id"' in text
    assert "varchar parent_id PK" in text  # the contract's primary key
    assert "timestamp_with_time_zone made_at" in text
    assert 'struct_list items "nested: child__items"' in text
    assert "child__items {" in text and 'varchar item_id "nested"' in text and 'integer qty "nested"' in text


def test_a_wide_box_is_trimmed_to_keys_and_featured(tiny: Path, monkeypatch) -> None:
    monkeypatch.setattr(erd, "TRIM_OVER", 3)
    monkeypatch.setattr(erd, "FEATURED", {"child": ("made_at",)})
    text = "\n".join(_render(tiny))
    child = text.split("child {")[1].split("}")[0]
    assert "child_id" in child and "parent_id" in child and "other_id" in child and "items" in child
    assert "made_at" in child and 'more columns "+0 more"' not in child
    monkeypatch.setattr(erd, "FEATURED", {})
    child = "\n".join(_render(tiny)).split("child {")[1].split("}")[0]
    assert "made_at" not in child and 'more columns "+1 more"' in child
    assert "more columns" not in "\n".join(_render(tiny)).split("parent {")[1]  # 2 columns: not trimmed
    monkeypatch.setattr(erd, "FEATURED", {"child": ("gone",)})
    with pytest.raises(SystemExit, match="gone"):
        _render(tiny)


def test_internal_boxes_show_keys_only_without_a_more_line(tiny: Path) -> None:
    text = "\n".join(_render(tiny, keys_only=True))
    assert "made_at" not in text and "more columns" not in text and "parent_id PK" in text


def test_missing_relationships_listed_from_the_built_columns(tiny: Path) -> None:
    tables, _ = erd.parse_dbterd(_DBTERD)
    # parent_id is the parent's own key; child_id is in the child's key and has no relationship.
    assert erd.missing_relationships(erd.load(tiny), tables, ["child", "parent"]) == [
        ("child", "child_id", True),
        ("child", "other_id", False),
    ]


def test_grain_from_description_or_not_stated(tiny: Path) -> None:
    entities = erd.load(tiny)
    assert erd.grain_text(entities["parent"]) == "One row per parent."
    assert erd.grain_text(entities["child"]) == "Not stated in the model's description."


def test_entity_table_counts_every_built_column(tiny: Path) -> None:
    tables, _ = erd.parse_dbterd(_DBTERD)
    [_, _, row, _] = erd._entity_table(erd.load(tiny), tables, ["child", "parent"])
    assert row.startswith("| `child` | marts | 6 |")


def test_warn_relationship_is_marked(tiny: Path) -> None:
    schema = tiny / "dbt/models/marts/_m.yml"
    schema.write_text(
        schema.read_text().replace(
            "field: parent_id}\n", "field: parent_id}\n              config: {severity: warn}\n"
        )
    )
    assert 'parent ||--o{ child : "parent_id (warn)"' in "\n".join(_render(tiny))


def test_deterministic_whatever_the_file_order(tiny: Path) -> None:
    first = _render(tiny)
    # The same models split over two files read in the other order give the same diagram.
    shutil.move(tiny / "dbt/models/marts/_m.yml", tiny / "dbt/models/marts/z.yml")
    assert _render(tiny) == first


def test_mermaid_lines_are_valid(tiny: Path) -> None:
    for s in (ln.strip() for ln in _render(tiny)[2:-1]):
        if not s or s == "}":
            continue
        if "--" in s:
            assert re.fullmatch(r'\w+ (\|\||\|o)--(o\{|\|\|) \w+ : "[^"]+"', s), s
        elif s.endswith("{"):
            assert re.fullmatch(r"[A-Za-z_]\w* \{", s), s
        else:
            assert re.fullmatch(r'[a-z][a-z0-9_]* [A-Za-z_]\w*( (PK|FK|UK)(, (PK|FK|UK))*)?( "[^"]*")?', s), s


def test_derived_keys_and_invariant_tests_are_checked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(erd, "FEATURED", {})  # the stand-in tables below have one column each
    # The generator refuses a derived key whose expression left its file, and an invariant whose test is gone.
    shutil.copytree(
        ROOT / "dbt", tmp_path / "dbt", ignore=shutil.ignore_patterns("target", "logs", "dbt_packages")
    )
    shutil.copytree(ROOT / "contracts", tmp_path / "contracts")
    (tmp_path / "src/coffeedata/adapters").mkdir(parents=True)
    shutil.copy(ROOT / "src/coffeedata/adapters/generic.py", tmp_path / "src/coffeedata/adapters/generic.py")
    entities = erd.load(tmp_path)
    tables = {n: erd.Table(n, [("x", "varchar")]) for n in erd.MAIN}
    edges = [  # the declared edges, as dbterd would draw them
        erd.Edge(n, c.name, parent, pcol)
        for n, e in entities.items()
        for c in e.columns.values()
        for parent, pcol, _ in c.fks
    ]
    text = erd.render_main(entities, tables, edges, tmp_path)
    assert text.count("| `variant_id` |") == 1  # one row, both files that make it
    for name, _ in erd.INVARIANTS:
        assert f"[`{name}`](../dbt/tests/{name}.sql)" in text
    (tmp_path / "dbt/tests/run_is_complete.sql").unlink()
    with pytest.raises(SystemExit, match="run_is_complete"):
        erd.render_main(entities, tables, edges, tmp_path)
    stg = tmp_path / "dbt/models/intermediate/int_snapshots.sql"
    stg.write_text(stg.read_text().replace("v.variant_id || '#' || (i - 1)", "v.variant_id"))
    with pytest.raises(SystemExit, match="int_snapshots"):
        erd.render_main(entities, tables, edges, tmp_path)


def test_committed_main_erd_shows_the_real_shape() -> None:
    text = (ROOT / erd.OUT_MAIN).read_text()
    assert 'base_snapshots ||--o{ base_snapshots__variants : "nested in variants"' in text
    assert "untyped" not in text  # every type is the built relation's
    assert "`roaster_id \\|\\| ':' \\|\\| product_id`" in text
    for name in (
        "public_price_event",
        "public_market_weekly",
        "dim_coffee",
        "dim_equipment",
        "base_snapshots",
    ):
        row = next(ln for ln in text.splitlines() if ln.startswith(f"| `{name}` |"))
        assert "| One row per " in row, row


def _edit(root: Path, old: str, new: str) -> None:
    schema = root / "dbt/models/marts/_m.yml"
    text = schema.read_text()
    assert old in text
    schema.write_text(text.replace(old, new))


def test_nullable_grain_columns_are_marked_and_optional(tiny: Path) -> None:
    _edit(tiny, "columns: [child_id, line]}", "columns: [child_id, line], may_be_empty: [line]}")
    _edit(
        tiny,
        "      - name: other_id\n",
        "      - name: line\n        data_tests:\n          - relationships:\n"
        "              arguments: {to: ref('parent'), field: parent_id}\n      - name: other_id\n",
    )
    entities = erd.load(tiny)
    assert not entities["child"].columns["line"].not_null
    assert entities["child"].columns["child_id"].not_null
    text = "\n".join(_render(tiny, _DBTERD + '  "CHILD" }|--|| "PARENT": parent_id--line\n'))
    assert 'integer line PK, FK "nullable; to parent.parent_id"' in text
    assert 'parent |o--o{ child : "line"' in text
    assert "nullable: line" in erd.key_text(entities["child"])


def test_grain_severity_is_read(tiny: Path) -> None:
    _edit(
        tiny,
        "columns: [child_id, line]}\n",
        "columns: [child_id, line]}\n          config: {severity: warn}\n",
    )
    rows = erd._declared_tests(erd.load(tiny), ["child"])
    assert any("`unique_key` | warn |" in r for r in rows), rows


def test_a_warn_grain_is_no_primary_key(tiny: Path) -> None:
    """A warn grain may repeat (stg_probes), so it is not drawn or listed as the entity's key."""
    _edit(
        tiny,
        "columns: [child_id, line]}\n",
        "columns: [child_id, line]}\n          config: {severity: warn}\n",
    )
    e = erd.load(tiny)["child"]
    assert "line" not in e.pk
    assert "unique_key (warn, not a key): child_id, line" in erd.key_text(e)


def test_a_unique_foreign_key_is_one_to_one(tiny: Path) -> None:
    entities = erd.load(tiny)
    tables, edges = erd.parse_dbterd(_DBTERD)
    entities["child"].col("parent_id").unique = True
    entities["child"].col("parent_id").not_null = True
    lines, _ = erd.diagram(entities, tables, edges, ["child", "parent"], keys_only=False)
    assert 'parent ||--|| child : "parent_id"' in "\n".join(lines)
    entities["child"].col("parent_id").not_null = False
    lines, _ = erd.diagram(entities, tables, edges, ["child", "parent"], keys_only=False)
    assert 'parent |o--o| child : "parent_id"' in "\n".join(lines)


def test_a_declared_edge_dbterd_left_out_fails(tiny: Path) -> None:
    """A relationships test dbterd doesn't draw (e.g. a custom name without 'relationships') stops generation."""
    entities = erd.load(tiny)
    tables, edges = erd.parse_dbterd(_DBTERD)
    with pytest.raises(SystemExit, match="didn't draw"):
        erd.diagram(entities, tables, [], ["child", "parent"], keys_only=False)


def test_edges_to_entities_outside_are_listed(tiny: Path) -> None:
    _edit(
        tiny,
        "              arguments: {to: ref('parent'), field: parent_id}\n      - name: other_id\n",
        "              arguments: {to: ref('parent'), field: parent_id}\n"
        "          - relationships:\n              arguments: {to: ref('other'), field: other_key}\n"
        "      - name: other_id\n",
    )
    (tiny / "dbt/models/marts/other.sql").write_text("select 1\n")
    entities = erd.load(tiny)
    tables, edges = erd.parse_dbterd(_DBTERD)
    lines, outside = erd.diagram(entities, tables, edges, ["child", "parent"], keys_only=False)
    assert 'parent ||--o{ child : "parent_id"' in "\n".join(lines)
    assert outside == ["`child.parent_id` -> `other.other_key` (error)"]
    assert sum("`relationships`" in r for r in erd._declared_tests(entities, ["child"])) == 2


def test_layer_of_a_root_model_and_an_unknown_folder(tiny: Path) -> None:
    (tiny / "dbt/models/at_root.sql").write_text("select 1\n")
    assert erd.load(tiny)["at_root"].layer == "unknown"
    assert ("unknown", ["at_root"]) in erd.internal_layers(erd.load(tiny))
    (tiny / "dbt/models/newfolder").mkdir()
    (tiny / "dbt/models/newfolder/stray.sql").write_text("select 1\n")
    with pytest.raises(SystemExit, match="newfolder"):
        erd.load(tiny)


def test_plain_struct_is_one_to_one(tiny: Path) -> None:
    drawing = _DBTERD.replace("    timestamp", "    struct(w-integer) shape\n    timestamp")
    text = "\n".join(_render(tiny, drawing))
    assert 'child ||--|| child__shape : "nested in shape"' in text
    assert 'child ||--o{ child__items : "nested in items"' in text


def test_no_artifacts_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="make erd"):
        erd.generate(ROOT, tmp_path)


def test_severity_after_nested_parentheses(tmp_path: Path) -> None:
    (tmp_path / "dbt/tests").mkdir(parents=True)
    (tmp_path / "dbt/tests/t.sql").write_text(
        "{{ config(enabled=var('x', true), severity='warn') }}\nselect 1\n"
    )
    (tmp_path / "dbt/tests/u.sql").write_text("select 1\n")
    assert erd._test_severity(tmp_path, "t") == "warn"
    assert erd._test_severity(tmp_path, "u") == "error"


def test_a_contracts_keys_and_the_references_it_only_warns_of(tiny: Path) -> None:
    """A contracted model's keys come from contracts/facts.json. A key that only warns is no identity, and a
    reference that only warns, which dbterd can't draw, is added and marked."""
    column = {"required": True, "unique": False, "references": [], "only_warns": []}
    to_parent = {"references": ["parent.parent_id"]}
    child = {
        "model": "child", "key": ["child_id", "line"], "only_warns": [],
        "columns": [column | {"name": "child_id"}, column | {"name": "line", "required": False},
                    column | {"name": "parent_id"} | to_parent,
                    column | {"name": "other_id", "only_warns": ["relationships"]} | to_parent],
    }  # fmt: skip

    def loaded() -> erd.Entity:
        facts = json.loads(json.dumps(_FACTS))
        facts["contracts"][0]["tables"].append(child)
        (tiny / "contracts/facts.json").write_text(json.dumps(facts))
        return erd.load(tiny)["child"]

    e = loaded()
    assert e.pk == ["child_id", "line"] and e.grain_nullable == ["line"]
    assert e.yaml_path == "contracts/models/marts.odcs.yaml"
    assert e.columns["parent_id"].fks == [("parent", "parent_id", "error")]
    assert e.columns["other_id"].fks == [("parent", "parent_id", "warn")]
    assert e.warned == [erd.Edge("child", "other_id", "parent", "parent_id")]
    child["only_warns"] = ["primaryKey"]
    assert loaded().pk == [] and loaded().grain == ["child_id", "line"]
