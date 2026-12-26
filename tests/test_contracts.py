"""What only this repository can say of the public contract (contracts/public-catalog.odcs.yaml). covenant writes dbt's
contracts and tests of the public tables from it and checks both, with the product that serves them
(tests/test_generated_models.py); these hold the numbers the contract states to the dbt vars its rules use, and what
its context tells an AI agent.
"""

import json
from pathlib import Path

import jsonschema
import pytest
import yaml

ROOT = Path(__file__).parent.parent
CONTRACTS = ROOT / "contracts"
ODCS = yaml.safe_load((CONTRACTS / "public-catalog.odcs.yaml").read_text())
ODPS = yaml.safe_load((CONTRACTS / "coffee-data.odps.yaml").read_text())
DBT_VARS = yaml.safe_load((ROOT / "dbt/dbt_project.yml").read_text())["vars"]


def _validator(name: str):
    schema = json.loads((CONTRACTS / "schemas" / name).read_text())
    return jsonschema.validators.validator_for(schema)(schema)


@pytest.mark.parametrize(
    "doc, schema",
    [(ODCS, "odcs-json-schema-v3.2.0.json"), (ODPS, "odps-json-schema-v1.1.0.json")],
    ids=["odcs", "odps"],
)
def test_documents_follow_the_bitol_standards(doc, schema):
    v = _validator(schema)
    assert [e.message for e in v.iter_errors(doc)] == []
    assert list(v.iter_errors(doc | {"apiVersion": "v9.9.9"}))  # the validator does catch a bad document


def test_the_product_serves_this_contract():
    # The ODPS output port is the only link between product and contract: ODCS deprecated dataProduct in v3.1.0.
    assert [p["contractId"] for p in ODPS["outputPorts"]] == [ODCS["id"]]
    assert [p["version"] for p in ODPS["outputPorts"]] == [ODCS["version"]]  # a breaking change bumps both
    assert "dataProduct" not in ODCS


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
