"""The files a build is handed beside the lake (dbt/macros/lake.sql): the owner's decisions, the owner's keyword filters,
the seed list of roasters and the chain overrides. Only a build that is handed no decisions or filters has none: a file that isn't there, or
can't be read, stops it, since a build without the owner's exclusions would publish what the owner took out."""

import duckdb
import pytest

from coffeedata import decisions, registry

from .help_dbt import FIX, run_dbt
from .lakehelp import contract, needs_dbt

pytestmark = needs_dbt
# Each table's contract, model and dbt variable, with what the variable names for a file at `path`.
HANDED = {
    "owner_decisions": ("decisions", "stg_decisions", "decisions_path", lambda path: path),
    "keyword_filters": ("prefilter", "stg_prefilter", "prefilter_path", lambda path: path),
    "roaster_list": ("roasters", "stg_roaster_seed", "config_dir", lambda path: path.parent),
    "chain_overrides": ("chains", "dec_chain_overrides", "chains_path", lambda path: path),
}


def _read(lake, tmp_path, table, **variables):
    """dbt builds the table's model over what it was handed: how it ended, and the rows if it did."""
    model = HANDED[table][1]
    r = run_dbt(lake, tmp_path, "run", "--select", f"base_{table}", model, **variables)
    if r.returncode:
        return r.stdout, None
    with duckdb.connect(str(tmp_path / "coffee.duckdb"), read_only=True) as con:
        return r.stdout, con.execute(f"select * from {model}").fetchall()


def _file(tmp_path, table):
    """Where a build finds the table's file: config_dir names a folder."""
    (tmp_path / "handed").mkdir()
    return tmp_path / "handed" / ("roasters.csv" if table == "roaster_list" else "handed.parquet")


def test_each_contract_names_its_variable():
    for table, (name, _, variable, _) in HANDED.items():
        (found,) = contract(name)["schema"]
        assert found["name"] == table
        assert found["customProperties"] == [{"property": "dbtVariable", "value": variable}]


@pytest.mark.parametrize("table", ["owner_decisions", "keyword_filters"])
def test_without_the_variable_there_are_no_rows(lake, tmp_path, table):
    said, rows = _read(lake, tmp_path, table)
    assert rows == [], said[-2000:]


@pytest.mark.parametrize("table", HANDED)
def test_a_variable_that_names_no_file_stops_the_build(lake, tmp_path, table):
    _, _, variable, given = HANDED[table]
    said, rows = _read(lake, tmp_path, table, **{variable: str(given(_file(tmp_path, table)))})
    assert rows is None and "No files found" in said, said[-2000:]


@pytest.mark.parametrize("text", ["", "not the file\n"])
@pytest.mark.parametrize("table", HANDED)
def test_a_file_that_cannot_be_read_stops_the_build(lake, tmp_path, table, text):
    """An empty file too: a copy that broke off is not a list of nothing."""
    path = _file(tmp_path, table)
    path.write_text(text)
    _, _, variable, given = HANDED[table]
    said, rows = _read(lake, tmp_path, table, **{variable: str(given(path))})
    assert rows is None, said[-2000:]


def test_what_is_handed_is_read(lake, tmp_path):
    filters = decisions.write_prefilter(
        {"prefilter": [{"phrase": "gift card", "field": "title"}]}, None, tmp_path / "it's.parquet"
    )
    _, rows = _read(lake, tmp_path, "keyword_filters", prefilter_path=str(filters))
    assert rows == [("gift card", "title", True, False, "title:gift card")]
    _, rows = _read(lake, tmp_path, "roaster_list")
    assert rows and len(rows) == len((FIX / "roasters.csv").read_text().splitlines()) - 1


SEEDED = {"cariboucoffee.com", "cleaneatz.com", "coffeebean.com", "peets.com"}


def _chains(lake, tmp_path, doc):
    """What dbt reads for a build of this snapshot, as `coffeedata build` hands it over."""
    path = decisions.write_chains(doc, tmp_path / "chains.parquet")
    said, rows = _read(lake, tmp_path, "chain_overrides", **({"chains_path": str(path)} if path else {}))
    assert rows is not None, said[-2000:]
    return dict(rows)


def test_a_snapshots_chain_flags_replace_the_seed(lake, tmp_path):
    """Either way over the store count, and the seed's peets.com, a chain only there, has no override."""
    given = [{"roaster_id": "one.com", "chain": True}, {"roaster_id": "o'neil.com", "chain": False}]
    doc = decisions.snapshot("s1", "t", [], chains=given)
    assert _chains(lake, tmp_path, doc) == {"one.com": True, "o'neil.com": False}


def test_an_empty_list_of_chain_flags_means_no_override(lake, tmp_path):
    """The owner cleared every chain flag and published it: no override at all, the seed's neither."""
    assert _chains(lake, tmp_path, decisions.snapshot("s1", "t", [], chains=[])) == {}


@pytest.mark.parametrize("doc", [None, decisions.snapshot("s1", "t", [])], ids=["no snapshot", "no field"])
def test_a_snapshot_without_chain_flags_leaves_the_seed(lake, tmp_path, doc):
    assert _chains(lake, tmp_path, doc) == dict.fromkeys(SEEDED, True)


@pytest.mark.parametrize("said", ["yes", "True", '""'])
def test_a_chain_override_that_is_neither_true_nor_false_fails_a_check(lake, tmp_path, said):
    path = tmp_path / "chains.csv"
    path.write_text(f"roaster_id,is_chain,reason\none.com,{said},a slip\n")
    done = run_dbt(lake, tmp_path, "build", "--select", "base_chain_overrides", chains_path=str(path))
    broken = [line for line in done.stdout.splitlines() if " FAIL " in line]
    assert done.returncode and len(broken) == 1 and "chain_overrides" in broken[0], done.stdout[-2000:]


def test_the_crawl_never_reads_a_missing_list_as_empty(lake, tmp_path):
    with pytest.raises(duckdb.IOException, match="No files found"):
        registry.state_models(lake, tmp_path / "roasters.csv")
