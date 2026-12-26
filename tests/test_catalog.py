"""coffeedata.catalog: a release's dim_coffee, whatever columns it was built with, says which coffees are current."""

import duckdb
import pytest

from coffeedata.catalog import COLUMNS, with_current

ROWS = """(values
    ('sale', true, 'available', false, false, 'Kenya'), ('out', true, 'sold_out', false, false, null),
    ('blend', true, 'available', false, true, 'Kenya'), ('twin', true, 'available', true, false, 'Kenya'),
    ('past', true, 'archived', false, false, 'Kenya'), ('gone', false, 'delisted', false, false, 'Kenya')
) t(coffee_id, is_listed, catalog_status, is_wholesale, is_blend, origin_country)"""


def _read(relation: str) -> tuple[set[str], dict[str, set[str]]]:
    con = duckdb.connect()
    con.execute(f"create table dim_coffee as {relation}")
    cols = {r[0] for r in con.execute("describe dim_coffee").fetchall()}
    rel = with_current("dim_coffee", cols)
    got = {
        c: {r[0] for r in con.execute(f"select coffee_id from {rel} where {c}").fetchall()} for c in COLUMNS
    }
    after = {r[0] for r in con.execute(f"describe select * from {rel}").fetchall()}
    assert after == cols | set(COLUMNS)  # nothing else is added to the release's columns
    return cols, got


def test_a_release_from_before_the_columns_is_read_by_dbts_own_rule():
    _, got = _read(f"select * from {ROWS}")
    assert got["is_current"] == {"sale", "out", "blend", "twin"}
    assert got["is_retail_current"] == {"sale", "out", "blend"}
    assert got["is_single_origin"] == {"sale"}


def test_a_release_with_the_columns_is_taken_at_its_word():
    _, got = _read(f"select *, false as is_current, coffee_id = 'past' as is_retail_current, "
                   f"false as is_single_origin from {ROWS}")  # fmt: skip
    assert got == {"is_current": set(), "is_retail_current": {"past"}, "is_single_origin": set()}


@pytest.mark.parametrize("lacks, retail", [("is_wholesale", {"sale", "out", "blend", "twin"}),
                                           ("catalog_status", {"sale", "out", "blend", "past"})])  # fmt: skip
def test_a_column_older_than_the_rule_counts_every_coffee(lacks, retail):
    """Before is_wholesale a release held retail coffees only; before catalog_status it had no archived back catalog."""
    _, got = _read(f"select * exclude ({lacks}) from {ROWS}")
    assert got["is_retail_current"] == retail
