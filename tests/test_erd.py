"""scripts/erd.py: the ERD is generated from the dbt YAML and the public contract, deterministically, with edges only
for declared relationships tests, and the committed docs/ERD*.md are exactly what it writes."""

import importlib.util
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
      - grain:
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
      - name: items
        data_type: struct("item_id" varchar, "qty" integer)[]
"""

_CONTRACT = """\
apiVersion: v3.2.0
kind: DataContract
schema:
- name: parent
  properties:
  - name: parent_id
    physicalType: varchar
    primaryKey: true
    primaryKeyPosition: 1
    required: true
"""


@pytest.fixture
def tiny(tmp_path: Path) -> Path:
    (tmp_path / "dbt/models/marts").mkdir(parents=True)
    (tmp_path / "dbt/models/marts/_m.yml").write_text(_SCHEMA)
    for m in ("parent", "child"):
        (tmp_path / f"dbt/models/marts/{m}.sql").write_text("select 1\n")
    (tmp_path / "dbt/seeds").mkdir(parents=True)
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts/public-catalog.odcs.yaml").write_text(_CONTRACT)
    return tmp_path


def _render(root: Path) -> list[str]:
    entities = erd.load(root)
    lines, _ = erd.diagram(entities, ["child", "parent"], keys_only=False)
    return lines


def test_edges_only_from_declared_relationships(tiny: Path) -> None:
    lines = _render(tiny)
    edges = [ln.strip() for ln in lines if "--" in ln]
    # One declared relationship and one nested struct; other_id, though named like a key of parent, has no edge.
    assert edges == ['child ||--o{ child__items : "nested in items"', 'parent ||--o{ child : "parent_id"']


def test_keys_types_and_nested_struct(tiny: Path) -> None:
    text = "\n".join(_render(tiny))
    assert "untyped child_id PK" in text and "untyped line PK" in text  # the grain test's columns
    assert 'untyped parent_id FK "to parent.parent_id"' in text
    assert "varchar parent_id PK" in text  # the contract's type and primary key
    assert 'struct_list items "nested: child__items"' in text
    assert "child__items {" in text and 'varchar item_id "nested"' in text and 'integer qty "nested"' in text


def test_missing_relationships_listed(tiny: Path) -> None:
    entities = erd.load(tiny)
    # parent_id is the parent's own key; child_id is in the child's key and has no relationship.
    assert erd.missing_relationships(entities, ["child", "parent"]) == [
        ("child", "child_id", True),
        ("child", "other_id", False),
    ]


def test_grain_from_description_or_not_stated(tiny: Path) -> None:
    entities = erd.load(tiny)
    assert erd.grain_text(entities["parent"]) == "One row per parent."
    assert erd.grain_text(entities["child"]) == "Not stated in the model's description."


def test_warn_relationship_is_marked(tiny: Path) -> None:
    schema = tiny / "dbt/models/marts/_m.yml"
    schema.write_text(
        schema.read_text().replace(
            "field: parent_id}\n", "field: parent_id}\n              config: {severity: warn}\n"
        )
    )
    text = "\n".join(_render(tiny))
    assert 'parent ||--o{ child : "parent_id (warn)"' in text


def test_deterministic_whatever_the_file_order(tiny: Path) -> None:
    first = _render(tiny)
    # The same models split over two files read in the other order give the same diagram.
    shutil.move(tiny / "dbt/models/marts/_m.yml", tiny / "dbt/models/marts/z.yml")
    assert _render(tiny) == first


def test_mermaid_identifiers_are_valid() -> None:
    entities = erd.load()
    for text in erd.generate().values():
        for block in re.findall(r"```mermaid\n(.*?)```", text, flags=re.S):
            for line in block.splitlines()[1:]:
                s = line.strip()
                if not s or s == "}":
                    continue
                if "--" in s:
                    assert re.fullmatch(r'\w+ (\|\||\|o)--o\{ \w+ : "[^"]+"', s), s
                elif s.endswith("{") or " " not in s:
                    assert re.fullmatch(r"[A-Za-z_]\w*( \{)?", s), s
                else:
                    assert re.fullmatch(
                        r'[a-z][a-z0-9_]* [A-Za-z_]\w*( (PK|FK|UK)(, (PK|FK|UK))*)?( "[^"]*")?', s
                    ), s
    assert set(erd.MAIN) <= set(entities)


def test_output_is_stable_and_has_no_machine_details() -> None:
    first = erd.generate()
    assert erd.generate() == first
    for text in first.values():
        assert str(ROOT) not in text
        assert not re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:", text)


def test_committed_erd_is_current() -> None:
    for rel, text in erd.generate().items():
        assert (ROOT / rel).read_text() == text, f"{rel} is stale: run `make erd`"


def test_derived_keys_and_invariant_tests_are_checked(tmp_path: Path) -> None:
    # The generator refuses a derived key whose expression left its file, and an invariant whose test is gone.
    shutil.copytree(
        ROOT / "dbt", tmp_path / "dbt", ignore=shutil.ignore_patterns("target", "logs", "dbt_packages")
    )
    shutil.copytree(ROOT / "contracts", tmp_path / "contracts")
    (tmp_path / "src/coffeedata/adapters").mkdir(parents=True)
    shutil.copy(ROOT / "src/coffeedata/adapters/generic.py", tmp_path / "src/coffeedata/adapters/generic.py")
    erd.render_main(erd.load(tmp_path), tmp_path)
    (tmp_path / "dbt/tests/run_is_complete.sql").unlink()
    with pytest.raises(SystemExit, match="run_is_complete"):
        erd.render_main(erd.load(tmp_path), tmp_path)
    stg = tmp_path / "dbt/models/staging/stg_snapshots.sql"
    stg.write_text(
        stg.read_text().replace("s.roaster_id || ':' || s.product_id as coffee_id", "x as coffee_id")
    )
    with pytest.raises(SystemExit, match="stg_snapshots"):
        erd.render_main(erd.load(tmp_path), tmp_path)


def test_main_erd_shows_the_real_shape() -> None:
    text = erd.generate()[erd.OUT_MAIN]
    assert 'base_snapshots ||--o{ base_snapshots__variants : "nested in variants"' in text
    assert "`variant_id`" in text and "#<i>" in text
    assert "`roaster_id \\|\\| ':' \\|\\| product_id`" in text
    for name, _ in erd.INVARIANTS:
        assert f"[`{name}`](../dbt/tests/{name}.sql)" in text


def _edit(root: Path, old: str, new: str) -> None:
    schema = root / "dbt/models/marts/_m.yml"
    text = schema.read_text()
    assert old in text
    schema.write_text(text.replace(old, new))


def test_nullable_grain_columns_are_marked_and_optional(tiny: Path) -> None:
    _edit(tiny, "columns: [child_id, line]}", "columns: [child_id, line], nullable: [line]}")
    _edit(
        tiny,
        "      - name: other_id\n",
        "      - name: line\n        data_tests:\n          - relationships:\n"
        "              arguments: {to: ref('parent'), field: parent_id}\n      - name: other_id\n",
    )
    entities = erd.load(tiny)
    assert not entities["child"].columns["line"].not_null
    assert entities["child"].columns["child_id"].not_null
    text = "\n".join(_render(tiny))
    assert 'untyped line PK, FK "nullable; to parent.parent_id"' in text
    assert 'parent |o--o{ child : "line"' in text
    assert "nullable: line" in erd.key_text(entities["child"])


def test_grain_severity_is_read(tiny: Path) -> None:
    _edit(
        tiny,
        "columns: [child_id, line]}\n",
        "columns: [child_id, line]}\n          config: {severity: warn}\n",
    )
    rows = erd._declared_tests(erd.load(tiny), ["child"])
    assert any("`grain` | warn |" in r for r in rows), rows


def test_every_relationships_test_on_a_column_is_kept(tiny: Path) -> None:
    _edit(
        tiny,
        "              arguments: {to: ref('parent'), field: parent_id}\n      - name: other_id\n",
        "              arguments: {to: ref('parent'), field: parent_id}\n"
        "          - relationships:\n              arguments: {to: ref('other'), field: other_key}\n"
        "      - name: other_id\n",
    )
    (tiny / "dbt/models/marts/other.sql").write_text("select 1\n")
    entities = erd.load(tiny)
    lines, outside = erd.diagram(entities, ["child", "parent"], keys_only=False)
    text = "\n".join(lines)
    assert 'parent ||--o{ child : "parent_id"' in text
    assert outside == ["`child.parent_id` -> `other.other_key` (error)"]
    rows = erd._declared_tests(entities, ["child"])
    assert sum("`relationships`" in r for r in rows) == 2


def test_layer_of_a_root_model_and_an_unknown_folder(tiny: Path) -> None:
    (tiny / "dbt/models/at_root.sql").write_text("select 1\n")
    assert erd.load(tiny)["at_root"].layer == "unknown"
    assert "## unknown" in erd.render_internal(erd.load(tiny))
    (tiny / "dbt/models/newfolder").mkdir()
    (tiny / "dbt/models/newfolder/stray.sql").write_text("select 1\n")
    with pytest.raises(SystemExit, match="newfolder"):
        erd.load(tiny)


def test_plain_struct_is_one_to_one(tiny: Path) -> None:
    _edit(
        tiny,
        "      - name: items\n",
        '      - name: shape\n        data_type: struct("w" integer)\n      - name: items\n',
    )
    text = "\n".join(_render(tiny))
    assert 'child ||--|| child__shape : "nested in shape"' in text
    assert 'child ||--o{ child__items : "nested in items"' in text


def test_hook_runs_on_seed_changes() -> None:
    import yaml

    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    hooks = [h for r in config["repos"] for h in r["hooks"] if h["id"] == "erd"]
    assert len(hooks) == 1
    assert re.search(hooks[0]["files"], "dbt/seeds/iso_3166_1.csv")


def test_severity_after_nested_parentheses(tmp_path: Path) -> None:
    (tmp_path / "dbt/tests").mkdir(parents=True)
    (tmp_path / "dbt/tests/t.sql").write_text(
        "{{ config(enabled=var('x', true), severity='warn') }}\nselect 1\n"
    )
    (tmp_path / "dbt/tests/u.sql").write_text("select 1\n")
    assert erd._test_severity(tmp_path, "t") == "warn"
    assert erd._test_severity(tmp_path, "u") == "error"
