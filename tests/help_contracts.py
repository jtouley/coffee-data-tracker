"""Shared test helpers, moved unchanged from test_contracts.py so other test modules don't import a test module."""

import json
from pathlib import Path

import jsonschema

ROOT = Path(__file__).parent.parent


CONTRACTS = ROOT / "contracts"


def _validator(name: str):
    schema = json.loads((CONTRACTS / "schemas" / name).read_text())
    return jsonschema.validators.validator_for(schema)(schema)
