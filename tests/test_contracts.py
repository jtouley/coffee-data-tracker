"""What only this repository can say of the public contract (contracts/public-catalog.odcs.yaml). covenant writes dbt's
contracts and tests of the public tables from it and checks both, with the product that serves them
(tests/test_generated_models.py); these hold the numbers the contract states to the dbt vars its rules use, and what
its context tells an AI agent.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
CONTRACTS = ROOT / "contracts"
ODCS = yaml.safe_load((CONTRACTS / "public-catalog.odcs.yaml").read_text())
DBT_VARS = yaml.safe_load((ROOT / "dbt/dbt_project.yml").read_text())["vars"]


def test_only_the_product_names_its_contract():
    assert "dataProduct" not in ODCS  # ODCS v3.1.0 deprecated it: the ODPS output port is the only link


def test_no_promise_of_a_public_table_only_warns():
    """covenant writes dbt's tests of each promise (keys, required columns, allowed values, foreign keys). A public
    table asks for none of the two ways to weaken one: every failure holds the release back."""
    said = [o for obj in ODCS["schema"] for o in (obj, *obj["properties"])]
    assert not {p["property"] for o in said for p in o.get("customProperties") or []} & {
        "promises",
        "keyMayBeEmpty",
    }


def test_thresholds_are_the_ones_dbt_uses():
    custom = {p["property"]: p["value"] for p in ODCS["customProperties"]}
    for var in (
        "volume_tolerance", "min_attempted_share", "min_ok_share", "max_run_age_days", "min_adapter_ok_share",
        "min_adapter_roasters", "band_k", "band_min_builds", "min_verdict_share",
    ):  # fmt: skip
        assert custom[var] == DBT_VARS[var], var
    sla = {p["property"]: p for p in ODCS["slaProperties"]}
    assert (sla["latency"]["value"], sla["latency"]["unit"]) == (DBT_VARS["max_run_age_days"], "d")


def test_a_release_is_compared_on_the_columns_its_contract_takes():
    """The dbt var compared_columns, by which a column the served release lacks is reported, names each column that
    rpt_previous_* take of it, and no other."""
    reports = yaml.safe_load((CONTRACTS / "models/reports.odcs.yaml").read_text())["schema"]
    source = {
        t["name"]: next(p["value"] for p in t["customProperties"] if p["property"] == "source")
        for t in reports
    }
    taken = {
        source[t["name"]]["served"]: [p["name"] for p in t["properties"]]
        for t in reports
        if isinstance(source[t["name"]], dict)
    }
    assert {t: set(c) for t, c in taken.items()} == {
        t: set(c) for t, c in DBT_VARS["compared_columns"].items()
    }


def test_the_ai_context_asks_questions_and_points_at_real_files():
    """The context guides AI agents: canonical questions only (no answers, the owner's choice), no context on columns
    (ODCS v3.2.0 allows it on the contract and tables), and every linked file in this repository exists."""
    contexts = [ODCS["context"]] + [o["context"] for o in ODCS["schema"] if "context" in o]
    assert {o["name"] for o in ODCS["schema"] if "context" in o} == {"public_coffee", "public_roaster"}
    for c in contexts:
        assert c["instructions"] and all("answer" not in q for q in c.get("verifiedStatements") or [])
    assert {c["id"] for c in ODCS["context"]["constraints"]} >= {"not-live", "no-opted-out-roasters"}
    assert all("context" not in p for o in ODCS["schema"] for p in o["properties"])
    repo = "https://github.com/jtouley/coffee-data-tracker/blob/main/"
    links = [d["url"] for d in ODCS["authoritativeDefinitions"]]
    assert links and all((ROOT / u.removeprefix(repo)).is_file() for u in links if u.startswith(repo))
