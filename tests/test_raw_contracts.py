"""The contracts between the services (contracts/internal/): each writer writes exactly its contract's columns, and
the values, files and links a contract names are the code's. covenant holds the rest (tests/test_generated_models.py
runs it): valid ODCS, the columns and types of lake.SCHEMAS, dbt's base models and their tests, a rule's enforcer that
exists, and a new version for each change (`covenant lint versions`)."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pyarrow as pa
import pytest
import yaml

from coffeedata import control, enrich, ingest, lake, quality, screen_verdict, verdict
from coffeedata.http import RequestStats
from coffeedata.lake import SCHEMAS, Lake
from coffeedata.models import CatalogItem, Enrichment, Roaster

from .lakehelp import INTERNAL_CONTRACTS, contract, contracted, contracted_values

ROOT = Path(__file__).parent.parent
REPO = "https://github.com/jtouley/coffee-data-tracker/blob/main/"
NAMES = sorted(f.name.partition(".")[0] for f in INTERNAL_CONTRACTS.glob("*.odcs.yaml"))
# Tables of lake.SCHEMAS that no contract describes yet: most hold a person's own rows, which only the app reads.
NO_CONTRACT = {
    "consents", "contacts", "invites", "llm_batches", "photos", "prefilter_samples", "ratings",
    "rec_responses", "recs_erasures", "users",
}  # fmt: skip


def _tables(name: str) -> dict[str, dict]:
    return {t["name"]: t for t in contract(name)["schema"]}


def test_every_lake_table_has_a_contract():
    """A new table of lake.SCHEMAS comes with a contract, or with a reason to join the ones that have none."""
    described = {t for name in NAMES for t in _tables(name)}
    # the importers' stands in their private project: contracts/ holds nothing of them (tests/test_importers.py)
    private = yaml.safe_load((ROOT / "dbt_importers/contracts/importer_raw.odcs.yaml").read_text())
    described |= {t["name"] for t in private["schema"]}
    assert set(SCHEMAS) - described == NO_CONTRACT


@pytest.mark.parametrize("name", NAMES)
def test_a_contract_says_whose_it_is_and_describes_every_column(name):
    """covenant.yaml's exclude_tables aren't dbt's, so covenant doesn't ask for their words."""
    doc = contract(name)
    assert doc["id"] == f"coffee-data-internal-{name}" and "internal" in doc["tags"]
    assert {"property": "audience", "value": "internal"} in doc["customProperties"]
    links = [d["url"] for d in doc["authoritativeDefinitions"]]
    assert links and all((ROOT / u.removeprefix(REPO)).is_file() for u in links), links
    for table in doc["schema"]:
        assert table["description"] and all(c["description"] for c in table["properties"]), table["name"]
    rules = [q for table in doc["schema"] for q in table.get("quality") or []]
    ids = [q["id"] for q in rules]
    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
    assert all(q["description"] and q["dimension"] and q["severity"] for q in rules)
    # A rule that no test holds says who does.
    unheld = [q for q in rules if "engine" not in q]
    assert all("enforcedBy" in {c["property"] for c in q["customProperties"]} for q in unheld)


@pytest.mark.parametrize("name", NAMES)
def test_columns_are_in_the_lakes_order_and_name_its_files(name):
    """covenant compares the columns and types with lake.SCHEMAS, in any order. dbt's base models take the contract's
    order, and lakeGlob says where a table's files are. One that a build is handed as a file is no table of the lake
    (tests/test_handed_files.py)."""
    for table, doc in _tables(name).items():
        handed = "dbtVariable" in {c["property"] for c in doc.get("customProperties") or []}
        assert handed != (table in SCHEMAS or doc["physicalType"] != "table"), table
        if doc["physicalType"] == "table" and not handed:
            assert list(contracted(name, table)) == SCHEMAS[table].names, table
            globs = [c["value"] for c in doc["customProperties"] if c["property"] == "lakeGlob"]
            assert globs == [(lake.GLOBS | lake.OPS_GLOBS)[table]], table


@pytest.mark.parametrize(
    "name, table, column, values",
    [
        ("raw", "fetches", "status", lake.FETCH_STATUSES),
        ("screen", "screens", "refusal", lake.SCREEN_REFUSALS),
        ("screen", "screens", "edge", lake.SCREEN_EDGES),
        ("screen", "screen_verdicts", "label", screen_verdict.LABELS),
        ("verdict", "verdicts", "label", verdict.LABELS),
        ("release", "run_overrides", "action", quality.OVERRIDE_ACTIONS),
        ("release", "serving_log", "action", quality.SERVING_ACTIONS),
    ],
)
def test_a_coded_columns_values_are_the_codes(name, table, column, values):
    """usage_events' are held in tests/test_usage_collector.py."""
    assert contracted_values(name, table, column) == list(values)


def test_ingest_writes_exactly_the_raw_contract():
    r = Roaster(roaster_id="x.com", name="X", host="x.com", platform="shopify")
    item = CatalogItem(roaster_id="x.com", product_id="1", handle="h", url="u", title="Coffee", platform="shopify",
                       body_hash="b1", body_text="text")  # fmt: skip
    res = ingest.Result(r, datetime(2026, 11, 2, tzinfo=UTC), items=[item], stats=RequestStats())
    rows = ingest.rows_for([res], date(2026, 11, 2), "b", set())
    assert set(rows) == {
        t for t, doc in _tables("raw").items() if doc["physicalType"] == "table"
    }  # no enrichment rows from a crawl (ELT)
    for table, out in rows.items():
        assert out and all(set(row) <= set(contracted("raw", table)) for row in out), table
    assert set(rows["fetches"][0]) == set(contracted("raw", "fetches"))
    assert set(rows["bodies"][0]) == set(contracted("raw", "bodies"))


def test_parked_files_follow_the_raw_contract(tmp_path):
    lake = Lake(str(tmp_path / "lake"))
    item = CatalogItem(roaster_id="x.com", product_id="1", handle="h", url="u", title="C", platform="shopify")
    ingest.save_parked(lake, "2026-11-02", "x.com", {"page": 2, "items": [item]})
    doc = json.loads(ingest.parked_path(lake, "2026-11-02", "x.com").read_text())
    parked = _tables("raw")["parked"]
    assert parked["physicalName"] == "parked/run_date=<date>/<roaster_id>.json"
    shape = {p["name"]: p for p in parked["properties"]}
    assert set(doc) == set(shape)
    assert set(doc["items"][0]) == {p["name"] for p in shape["items"]["items"]["properties"]}
    assert ingest.load_parked(lake, "2026-11-02")["x.com"]["page"] == 2


def test_inflight_markers_follow_the_raw_contract(tmp_path):
    from coffeedata import connectors, crashguard

    part = connectors.partition(Lake(str(tmp_path / "lake")), "generic", "2026-11-02")
    guard = crashguard.Guard(crashguard.root(part), "a1")
    guard.start("x.com")
    spec = _tables("raw")["inflight"]
    rel = (guard.dir / "x.com.json").relative_to(part.parents[2]).as_posix()
    assert rel == "raw/connector=generic/run_date=2026-11-02/_inflight/attempt=a1/x.com.json"
    assert (
        spec["physicalName"]
        == "raw/connector=<name>/run_date=<week>/_inflight/attempt=<attempt_id>/<roaster_id>.json"
    )
    assert set(json.loads((guard.dir / "x.com.json").read_text())) == {p["name"] for p in spec["properties"]}


def test_control_rows_follow_the_manifest_contract(tmp_path):
    lake = Lake(str(tmp_path / "lake"))
    control.finish(lake, control.start(lake, "crawl", "2026-11-02", "shopify", 3), "done", ok=2, errors=1,
                   first_contact={"stores": 3, "refused": 1})  # fmt: skip
    row = control.rows(lake, "2026-11-02")[0]
    assert list(row) == list(contracted("manifest", "job_manifests"))
    assert row["refusals"] == [{"ip": "unknown", "stores": 3, "refused": 1}]
    assert set(
        ingest.manifest_rows([Roaster(roaster_id="x.com", name="X", host="x.com")], date(2026, 11, 2), "m")[0]
    ) == set(contracted("manifest", "run_manifests"))


def test_ops_tables_follow_the_ops_contract(tmp_path, caplog):
    """The build's ops tables (quality.OPS_TABLES) are written beside the release under ops/, with exactly their
    contract's columns, in its order and types, whatever else the model has; they are never release tables (so
    never served, materialized, exported or hashed), and one that can't be written is only logged.
    tests/test_smoke_dbt.py checks the same against the real dbt models."""
    import duckdb
    import pyarrow.parquet as pq

    from coffeedata import public

    assert set(quality.OPS_TABLES) == set(_tables("ops"))
    assert not set(quality.OPS_TABLES) & (set(quality.RELEASE_TABLES) | set(public.PUBLIC_TABLES))
    lake = Lake(str(tmp_path / "lake"))
    con = duckdb.connect()
    for t in ("run_completeness", "product_decisions"):  # release_changes didn't build
        con.register("src", pa.Table.from_pylist([{}], schema=SCHEMAS[t]))
        # columns in another order and an extra one: the file still has the contract's, in its order
        con.execute(
            f"create table {t} as select 'x' as extra, * exclude (build_id, roaster_id), roaster_id from src"
        )
        con.unregister("src")
    written = quality.write_ops(lake, con, "2026-11-02", "b1")
    assert written == {"run_completeness": 1, "product_decisions": 1}
    assert "ops table release_changes not written" in caplog.text
    files = quality.ops_files(lake, "b1")
    assert set(files) == set(written) and quality.release_files(lake, "b1") == {}
    for t, f in files.items():
        assert (
            Path(f).relative_to(lake.root).as_posix()
            == f"releases/run_date=2026-11-02/build=b1/ops/{t}.parquet"
        )
        assert pq.read_schema(f).remove_metadata() == SCHEMAS[t], t
        assert pq.read_schema(f).names == list(contracted("ops", t))
        assert pq.read_table(f).column("build_id").to_pylist() == ["b1"]  # every row names its build
    # immutable, like the release: a second write of the same build's table is refused (and logged)
    assert quality.write_ops(lake, con, "2026-11-02", "b1") == {}


def test_enrichment_rows_follow_the_enrichment_contract():
    row = enrich._row({"roaster_id": "x.com", "product_id": "1", "body_hash": "b"}, Enrichment(method="llm"),
                      datetime(2026, 11, 2, tzinfo=UTC))  # fmt: skip
    assert set(row) == set(contracted("enrichment", "enrichments"))


def test_fetch_statuses_are_the_raw_contracts():
    """ok, error, unavailable (raw 1.2.0) and crashed (1.3.0): every status a crawl writes is in the contract."""
    assert contracted_values("raw", "fetches", "status") == ["ok", "error", "unavailable", "crashed"]
    r = Roaster(roaster_id="x.com", name="X", host="x.com", platform="shopify")
    now = datetime(2026, 11, 2, tzinfo=UTC)
    results = [ingest.Result(r, now, stats=RequestStats()), ingest.Result(r, now, error="boom", stats=RequestStats()),
               ingest.Result(r, now, error="Unavailable: closed", unavailable=True, stats=RequestStats()),
               ingest.Result(r, now, error="crashed: in flight when 2 attempts died", quarantined=True)]  # fmt: skip
    rows = ingest.rows_for(results, date(2026, 11, 2), "b", set())["fetches"]
    assert [x["status"] for x in rows] == ["ok", "error", "unavailable", "crashed"]
    # an ok fetch says whether it read the whole catalog (False: complete); the others have no catalog to qualify
    assert [x["partial"] for x in rows] == [False, None, None, None]
