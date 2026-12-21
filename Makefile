# Coffee Data. The lake is $COFFEEDATA_LAKE (default ./lake); set it to hf://datasets/<you>/<name> to publish.
SAMPLE ?=
# Claude's verdicts are required for a release: `coffeedata classify`, `build` and `weekly` fail without
# COFFEEDATA_VERDICT_MODEL and an Anthropic key. A local lake is for development, so make opts out explicitly
# (COFFEEDATA_ALLOW_RULES_ONLY=1: classify skips, the build's verdict gate is off); a remote lake (hf://, s3://)
# never does. Override with `make build COFFEEDATA_ALLOW_RULES_ONLY=`.
ifeq ($(findstring ://,$(COFFEEDATA_LAKE)),)
export COFFEEDATA_ALLOW_RULES_ONLY ?= 1
endif

.PHONY: install hooks fmt init weekly ingest probe discover enrich build site publish mcp app admin contracts erd lint sprawl sprawl-update sprawl-accept test test-only check-dbt test-dbt smoke clean

install:
	uv sync

init:  ## create the lake (and publish its schema files to a remote lake); make init PUBLIC=1 for a public dataset
	uv run coffeedata init $(if $(PUBLIC),--public)

weekly:  ## the full weekly run: discover (1st week), probe, ingest, enrich, build, publish, site
	uv run coffeedata weekly $(if $(SAMPLE),--sample $(SAMPLE))

ingest:  ## make ingest [SAMPLE=50]
	uv run coffeedata ingest $(if $(SAMPLE),--sample $(SAMPLE))

probe:
	uv run coffeedata probe

discover:
	uv run coffeedata discover overture
	uv run coffeedata discover osm

enrich:  ## Claude enrichment (needs ANTHROPIC_API_KEY)
	uv run coffeedata enrich

build:  ## dbt build from the lake + export marts
	uv run coffeedata build

site: build
	uv run coffeedata site

publish:
	uv run coffeedata publish

mcp:
	uv run coffeedata mcp

app:  ## the shot-logging app on http://localhost:8000, over the local lake (signed in as the owner unless SESSION_SECRET is set)
	COFFEEDATA_LOCAL_OWNER=1 uv run uvicorn app.main:app --reload --host $${HOST:-127.0.0.1} --port $${PORT:-8000}

admin:  ## the admin on http://localhost:8001 over the local lake, read-only; set ADMIN_SESSION_SECRET and ADMIN_ENROLL_TOKEN first (docs/admin/README.md)
	ADMIN_ORIGIN=$${ADMIN_ORIGIN:-http://localhost:8001} ADMIN_STATE_DIR=$${ADMIN_STATE_DIR:-build/admin-state} \
		uv run uvicorn --factory admin.main:create_app --host 127.0.0.1 --port 8001

hooks:  ## install the git pre-commit hooks
	uv run pre-commit install

fmt:
	uv run ruff check --fix src app admin tests
	uv run ruff format src app admin tests

contracts:  ## regenerate the internal ODCS contracts (contracts/internal/) from lake.SCHEMAS and contract_docs.py, the usage wire schema, and the dbt models generated from the contracts and dbt/staging.yml (dbt/models/base/, dbt/models/staging/generated/); then `make erd` if a model changed
	uv run python -m coffeedata.raw_contracts --all
	uv run python -m app.usage_events --write
	uv run python -m coffeedata.dbt_codegen --write

erd:  ## regenerate docs/ERD.md and docs/ERD-internal.md (about 1 min): the fixture dbt build, dbt docs generate, then dbterd and scripts/erd.py over its manifest and catalog. The smoke dbt test fails while they are stale
	ERD_WRITE=1 REQUIRE_DBT=1 uv run pytest -q -m smoke -p no:cacheprovider \
		tests/test_smoke_dbt.py::test_the_fixture_lake_builds_passes_the_gate_and_is_served

lint:  ## the same checks as the pre-commit hooks, on every file, then the sprawl checks too slow for a commit
	uv run pre-commit run --all-files
	$(MAKE) --no-print-directory sprawl

sprawl:  ## dead code, dead fixtures, and fixed clones left in .jscpd-baseline.json; the commit hooks run the rest
	uv run python scripts/check_sprawl.py --only dead-code,dead-fixtures
	uv run python scripts/check_jscpd_baseline.py

# jscpd --update-baseline rewrites .jscpd-baseline.json from the tree, so it also ADDS any new clone: read its diff.
sprawl-update:  ## after fixing sprawl: drop fixed findings from .sprawl-baseline.json, rewrite .jscpd-baseline.json (commit both)
	uv run python scripts/check_sprawl.py --update
	npx -y jscpd@5.4.4 --baseline .jscpd-baseline.json --update-baseline

sprawl-accept:  ## also add new sprawl findings, printing each (only for debt that moved; say why in the PR)
	uv run python scripts/check_sprawl.py --accept-new
	npx -y jscpd@5.4.4 --baseline .jscpd-baseline.json --update-baseline

UNIT_TESTS = uv run pytest -q -n auto -m "not smoke"

test: lint  ## offline: unit tests + dbt builds over synthetic lakes, one pytest-xdist worker per CPU; `make smoke` runs the rest
	$(UNIT_TESTS)

test-only:  ## `make test` without the lint first: CI's test job (ci's lint job runs the hooks)
	$(UNIT_TESTS)

CHECK_DBT_TESTS = tests/test_fixture_rows.py tests/test_lake.py tests/test_contracts.py tests/test_raw_contracts.py \
	tests/test_dbt_codegen.py

check-dbt:  ## before pushing a change under dbt/, to a contract or lake.SCHEMAS (about 2 min): fixture rows, contracts, the smoke dbt build, dbt's unit tests
	@export REQUIRE_DBT=1; s=0; \
	uv run pytest -q -n 2 -m "not dbt and not smoke" $(CHECK_DBT_TESTS) & rows=$$!; \
	uv run pytest -q -m smoke tests/test_smoke_dbt.py & smoke=$$!; \
	uv run pytest -q tests/test_dbt.py::test_dbt_unit_tests & unit=$$!; \
	wait $$rows || s=1; wait $$smoke || s=1; wait $$unit || s=1; exit $$s

test-dbt:  ## every test that builds dbt over a fixture lake (the `dbt` marker): as long as CI's test job, which runs them
	REQUIRE_DBT=1 uv run pytest -q -n auto -m "dbt and not smoke"

smoke:  ## the fast smoke suite CI requires on every PR: dbt, ingestion and web over the recorded fixtures, no network
	uv run pytest -q -m smoke $(if $(PART),tests/test_smoke_$(PART).py)

clean:
	rm -rf build dbt/target dbt/logs
