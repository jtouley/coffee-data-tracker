from datetime import UTC, date, datetime
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from coffeedata import enrich, extract

from .lakehelp import product, run

LLM_JSON = (
    '{"origin_country": "Kenya", "origin_region": null, "producer": null, "process": "washed", '
    '"varietals": [], "elevation_masl_min": null, "elevation_masl_max": null, "roast_level": null, '
    '"tasting_notes": ["blackcurrant"], "is_blend": false, "is_decaf": false}'
)


def msg(text=LLM_JSON, stop="end_turn"):
    return SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=text)])


def seed(lake, n=3):
    rid = "x.com"
    run(lake, "2026-10-26", rid, [product(str(i)) for i in range(n)])
    now = datetime(2026, 10, 26, 12, tzinfo=UTC)
    lake.write_partition(
        "bodies",
        "2026-10-26",
        "b",
        [
            {"body_hash": f"b{i}", "body_text": f"Body {i}", "first_seen_run": date(2026, 10, 26)}
            for i in range(n)
        ],
    )
    lake.write_partition(
        "enrichments",
        "2026-10-26",
        "r",
        [
            {
                "extracted_at": now,
                "roaster_id": rid,
                "product_id": str(i),
                "body_hash": f"b{i}",
                "method": "rules",
                "needs_llm": True,
                "origin_country": "Kenya" if i == 0 else None,
            }
            for i in range(n)
        ],
    )


class FakeClient:
    def __init__(self, fail_ids=()):
        self.calls, self.fail_ids = 0, set(fail_ids)
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **req):
        self.calls += 1
        body = req["messages"][0]["content"]
        if any(f"Body {i}" in body for i in self.fail_ids):
            raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
        return msg()


def test_pending_is_derived_and_failures_retry(lake, monkeypatch):
    seed(lake)
    assert len(enrich.pending(lake, 10)) == 3
    assert len(enrich.pending(lake, 2)) == 2  # the cap leaves the rest pending, not "done"
    client = FakeClient(fail_ids={1})
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_: client)
    out = enrich.run(lake, limit=10, run_date="2026-10-26")
    assert out == {"pending": 3, "enriched": 2, "errors": 1}  # connection error didn't abort the run
    left = enrich.pending(lake, 10)
    assert [p["product_id"] for p in left] == ["1"]  # only the failed one comes back
    rows = (
        lake.connect()
        .execute(
            f"select product_id, origin_country, process from {lake.scan('enrichments')} "
            "where method = 'llm' order by 1"
        )
        .fetchall()
    )
    assert rows == [("0", "Kenya", "washed"), ("2", "Kenya", "washed")]


def test_batches_in_flight_are_not_resubmitted_and_collect(lake, monkeypatch):
    seed(lake, n=3)
    monkeypatch.setattr(enrich, "SYNC_LIMIT", 1)
    results = {}

    class Batches:
        def create(self, requests):
            results["ids"] = [r["custom_id"] for r in requests]
            return SimpleNamespace(id="msgbatch_1")

        def retrieve(self, batch_id):
            return SimpleNamespace(processing_status="ended")

        def results(self, batch_id):
            ok = [
                SimpleNamespace(custom_id=c, result=SimpleNamespace(type="succeeded", message=msg()))
                for c in results["ids"][:2]
            ]
            return ok + [SimpleNamespace(custom_id=results["ids"][2], result=SimpleNamespace(type="errored"))]

    client = SimpleNamespace(messages=SimpleNamespace(batches=Batches()))
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_: client)
    assert enrich.run(lake, 10, "2026-10-26")["submitted"] == 3
    assert enrich.pending(lake, 10) == []  # in flight
    assert enrich.collect(lake, "2026-10-26") == {"collected": 2}
    assert len(enrich.pending(lake, 10)) == 1  # the errored item is pending again
    assert enrich.collect(lake, "2026-10-26") == {"collected": 0}  # collected once, never twice


def test_the_dbt_and_python_product_version_hashes_are_the_same_expression():
    """int_products.input_hash (dbt's product_input_hash macro) and products.INPUT_HASH_SQL (enrichment candidates,
    stored verdicts) must agree, or verdicts would silently stop applying. Same text, and the same value on a row."""
    import re
    from pathlib import Path

    import duckdb

    from coffeedata import products

    src = (Path(__file__).parents[1] / "dbt/macros/products.sql").read_text()
    body = re.search(r"{% macro product_input_hash\(.*?\) -%}(.*?){%- endmacro %}", src, re.S).group(1)
    dbt_sql = body.replace("{{ grams }}", "list_transform(s.variants, lambda v: v.grams)")
    dbt_sql = re.sub(
        r"(\w+) := {{ \1 }}", r"s.\1", dbt_sql
    )  # a field takes its column's name, which names it too
    py_sql = products.input_hash_sql("s")

    def norm(sql: str) -> str:
        return re.sub(r"\s+", " ", sql).replace("( ", "(").replace(" )", ")").strip()

    assert norm(dbt_sql) == norm(py_sql)
    row = """(select 'Ethiopia Guji' as title, 'Coffee' as product_type, ['single origin'] as tags, 'b1' as body_hash,
              [{'grams': 340}, {'grams': null}] as variants) s"""
    con = duckdb.connect()
    assert (
        con.execute(f"select {dbt_sql} from {row}").fetchone()
        == con.execute(f"select {py_sql} from {row}").fetchone()
    )


def test_the_weekly_cap_reads_listings_that_hint_at_a_process_first(lake):
    """Current single origins whose process the rules left empty, and whose listing has a process word, go to Claude
    ahead of the rest; an older version of a product does not, nor does a listing with no such word."""
    rid = "x.com"
    run(lake, "2026-10-19", rid, [product("2") | {"body_hash": "old2"}])
    run(lake, "2026-10-26", rid, [product(str(i)) for i in range(3)])
    texts = {
        "b0": "Body 0",
        "b1": "Body 1. The cherries were pulped and fermented overnight before drying.",
        "b2": "Body 2",
        "old2": "Body old2. Fermented in tanks.",
    }
    lake.write_partition(
        "bodies",
        "2026-10-26",
        "b",
        [{"body_hash": h, "body_text": t, "first_seen_run": date(2026, 10, 19)} for h, t in texts.items()],
    )
    order = [(p["product_id"], p["body_hash"]) for p in enrich.pending(lake, 10)]
    assert order[0] == ("1", "b1")
    # within the rest, coffees in stock before sold out (the site's process chart counts single origins in stock)
    assert all(p["in_stock"] for p in enrich.pending(lake, 10)[:3])
    assert set(order[1:]) == {("0", "b0"), ("2", "b2"), ("2", "old2")}
    assert [p["product_id"] for p in enrich.pending(lake, 1)] == ["1"]


@pytest.mark.parametrize(
    "title,tags,body,want",
    [
        ("Colombia Decaf", (), "Decaffeinated by the Swiss Water Process.", False),
        ("Colombia Decaf", (), "Washed, then Swiss Water decaffeinated.", True),
        # review of #256: the decaf wording in the title and tags, and the spellings that leaked
        ("Colombia Decaf – Swiss Water Process", (), "", False),
        ("Colombia Decaf", ("Swiss Water Process",), "", False),
        ("Colombia Decaf", (), "A natural decaf process.", False),
        ("Colombia Decaf", (), "Sugarcane EA process.", False),
        ("Colombia Decaf", (), "Sugarcane E.A. process.", False),
        ("Colombia Decaf", (), "The ethyl acetate process.", False),
        ("Colombia Decaf", (), "Swiss Water® Process.", False),
        # "e.a." only as its own word: "area processed" and "Guinea processed" keep their process word
        ("Colombia", (), "Huila area processed by hand", True),
        ("PNG", (), "Papua New Guinea processed at the mill", True),
    ],
)
def test_a_decaffeination_is_not_a_process_hint(title, tags, body, want):
    from coffeedata.models import CatalogItem, Enrichment

    it = CatalogItem(roaster_id="r", product_id="p", handle="", url="", title=title, platform="", tags=list(tags),
                     body_text=body)  # fmt: skip
    assert extract.process_first(it, Enrichment()) is want


def test_a_blend_is_not_put_first():
    from coffeedata.models import CatalogItem, Enrichment

    it = CatalogItem(
        roaster_id="r", product_id="p", handle="", url="", title="X Blend", platform="", body_text="washed"
    )
    assert not extract.process_first(it, Enrichment(is_blend=True))
