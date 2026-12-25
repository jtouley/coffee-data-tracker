# Contributing

This is a personal project with one owner. Issues are welcome; pull requests are accepted once the change is
agreed in an issue.

- **Bugs, questions and ideas:** open an issue on the
  [issue tracker](https://github.com/jtouley/coffee-data-tracker/issues), using a template (below).
- **Vulnerabilities:** don't describe them in an issue. Follow [SECURITY.md](SECURITY.md).
- **Pull requests:** open an issue first to agree the change. Then fork the repository, branch from `main`, open the pull request against
  `main` and link the issue. All checks must pass.

## Issues

Use the forms in `.github/ISSUE_TEMPLATE/` where one fits:

- **Bug:** what happened, what you expected and how to reproduce it.
- **Enhancement:** every product enhancement states its **target user**, the **problem**, a **measurable outcome**
  (a metric and a target) and **evidence of demand** (links, requests or data). A proposed approach is optional.
  An enhancement without a user, an outcome and evidence isn't prioritized until it has them.
- **Log a shot** and **Add a roaster** are the owner's own forms; the `issue-forms` workflow processes them
  automatically. Use the Bug or Enhancement form, or a blank issue, for anything else.

Blank issues stay enabled for questions and for the "Security contact request" in [SECURITY.md](SECURITY.md).

### Labels

The owner labels issues and pull requests at triage. An item can carry several.

| Label | Means |
|---|---|
| `customer-request` | Asked for by a user or customer. The issue links the request. |
| `data-quality` | Correctness of the published data: classification, prices, coverage, dbt tests. |
| `reliability` | Pipeline, crawler and app uptime: alerts, retries, recovery, CI health. |
| `security` | Hardening, secrets and access. Vulnerabilities themselves are reported privately. |
| `growth` | More coverage, users or reach: new regions, listings, integrations. |
| `good first issue` | Small and well scoped, with no cloud or lake access needed. A good place to start. |
| `bug` | Something is wrong. |
| `enhancement` | A new feature or a change to an existing one. |
| `documentation` | Docs only. |
| `dependencies`, `github_actions`, `python:uv`, `docker` | Dependency updates from Dependabot. |
| `help wanted` | The owner would welcome a pull request. |
| `question`, `duplicate`, `invalid`, `wontfix` | Triage outcomes. |
| `shot`, `roaster` | Reserved for the owner's issue forms, which the `issue-forms` workflow acts on. Don't use them elsewhere. |

## Setting up

```bash
make install   # uv sync
make hooks     # once: install the pre-commit hooks
make test      # make lint, then pytest
make check-dbt # before pushing a dbt, contract or lake.SCHEMAS change: about 2 minutes
make test-dbt  # every test that builds dbt over a fixture lake (the `dbt` marker); CI runs them
make smoke     # the fast smoke suite CI requires on every PR
make fmt       # ruff fix and format over src, app and tests
```

- The tests run offline, with recorded store responses (`tests/fixtures/`), mocked HTTP (`respx`), synthetic lakes
  and FastAPI's test client.
- One browser test (`tests/test_app_browser.py`) drives owner setup, sign-in and Log shot → Saved → Undo at phone
  width and runs axe on each screen; it needs Node with Playwright and axe-core (`npm ci` in `tests/browser`) and is
  skipped without them, except in CI.
- `make lint` runs the pre-commit hooks in `.pre-commit-config.yaml` on every file except `tests/fixtures/`, `eval/sealed/` and
  `contracts/schemas/`: whitespace, YAML/TOML, merge-conflict, large-file and private-key checks, `uv.lock` in step
  with `pyproject.toml`, ruff and ruff format on the Python files, and mypy over `src` and `app`. The first run
  downloads the hook repos, so it needs network once.
- Sprawl may not grow (`scripts/check_sprawl.py`). At commit, the hooks refuse any module under `tests/` importing a
  test module (shared setup goes in `conftest.py` or a helper such as `tests/lakehelp.py`), a fixture name defined
  in a second file, and a block copied from elsewhere (jscpd, `.jscpd.json`). `make lint` then runs `make sprawl`:
  dead functions, methods and classes (vulture, `[tool.vulture]` in `pyproject.toml`) and fixtures no test uses. What
  was there when the checks started is listed in `.sprawl-baseline.json` and `.jscpd-baseline.json`. Neither may
  keep a finding that is gone: the hooks and `make sprawl` fail until it is dropped. After fixing one, run
  `make sprawl-update` (needs Node for jscpd) and commit the smaller baselines with the fix. It only drops entries
  from `.sprawl-baseline.json`, but it rewrites `.jscpd-baseline.json` from the tree, which also adds any new
  clone, so read that diff before committing. When debt only moved (a duplicated fixture moved to a helper),
  `make sprawl-accept` adds it and prints each entry it adds; say why in the PR. Changing `[tool.check_sprawl]`,
  `[tool.vulture]` or `.jscpd.json` fails until `make sprawl-accept` records it. A function called only by name goes in
  `[tool.vulture]` `ignore_names`.
- CI (`.github/workflows/ci.yml`) runs on every pull request and push to `main`: a `lint` job runs `make lint`, and
  the `test` job runs `uv sync --locked`, installs Playwright and Chromium, and runs `make test-only` (pytest without
  the lint) with `REQUIRE_BROWSER=1`. Run `make lint` before every push, so CI fails only on real test failures;
  a change under `dbt/`, to a contract or to `lake.SCHEMAS` also runs `make check-dbt`.
- A test that builds dbt over a fixture lake is marked with `lakehelp.needs_dbt`, which gives it the `dbt` marker;
  one that runs dbt without it fails. A row a test writes through `Lake.write` (so `write_partition` too) or
  `lakehelp.old_file` must have the columns its contract requires (`tests/conftest.py`); `write_release`,
  `write_ops`, a direct `pq.write_table` or a DuckDB `copy` aren't checked. Build `builds` rows with
  `lakehelp.build_rows`.

## Requirements for a change

- `make test` passes.
- Code follows the ruff lint and format settings and the mypy settings in `pyproject.toml`.
- New features and bug fixes come with tests in `tests/`, or for dbt, a unit test in `dbt/models/unit_tests.yml`
  (model logic) or a data test in `dbt/tests/` (data rules). A bug fix includes a test that reproduces the bug.
- dbt models, tests and docs follow [`docs/dbt/CONVENTION.md`](docs/dbt/CONVENTION.md): the same raw builds the
  same output, every model has a description and a grain test, and published tables have contracts.
- Changes to heuristics or the classifier (classifying products, extracting attributes, matching bags to coffees,
  choosing a Claude model or prompt) follow the evaluation rules in [CLAUDE.md](CLAUDE.md), which scale the
  effort to the size of the change (step 9 covers small changes).
  The accuracy floors in `tests/test_classifier_accuracy.py` and `tests/test_wholesale_accuracy.py` are only ever
  raised.
- Don't commit data downloaded from the lake. Test fixtures and eval sets are the exception, in `tests/fixtures/`
  and `eval/`.

## License

The code is under the [MIT License](LICENSE). By contributing, you agree that your contribution is licensed
under the same license. The public dataset the project publishes is under CDLA-Permissive-2.0
([`licenses/CDLA-Permissive-2.0.txt`](licenses/CDLA-Permissive-2.0.txt)).
