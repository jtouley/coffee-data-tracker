# For every coding agent

Before you start, read [CLAUDE.md](CLAUDE.md): it holds this repo's own rules, whichever agent you are.

Then read the shared working agreement, `rules/AGENTS.md` in the private repo jtouley/playbook, and use its `skills/` for
reviews and fixes. It isn't on the web: use
`gh api repos/jtouley/playbook/contents/<path> -H 'Accept: application/vnd.github.raw'`, or attach the repo. If you can't
read it, say so and follow this repo's own rules, which win wherever they are stricter or state an exception.

## Tests

- Put new tests in `tests/<feature>/test_*.py`. When moving an existing root module, remove it from
  `tests/ci/flat_modules.txt`. Keep browser assets under `tests/browser/`.
- Never import another test module. Use feature-local support modules or `tests/help_<feature>.py` for
  shared setup. Register shared assertion helpers for rewriting in `tests/conftest.py`. Put fixtures in
  the nearest common conftest or import them explicitly where needed. Give distinct setups distinct names.
- Keep `DBT_SECOND` and `DBT_THIRD` paths relative to `tests/`. Update explicit workflow paths and
  `tests/ci/test_ci_parts.py` alongside moves. Other dbt tests default to part one.
- Run `make hooks` once. Node and npm are needed for copy detection. Run `make lint` for all hooks
  and one full-suite unused fixture check. Run `make check` for lint, offline tests and smoke.
  Use `uv run --frozen covenant lint --fix sprawl copies dead-fixtures` to retire resolved findings.
  Keep baselines shrinking.

## Public websites

For every public-facing website in this repository, including registry.coffee,
the catalog, legal pages and app.registry.coffee, use the upstream
[ui-research](https://aiforui.dev/skills/ui-research) skill (by Emil Kowalski,
MIT) before changing UI or flows. Do not vendor the skill files into this
repository. Finish the read-only research and share the recommendation
separately from implementation. Keep research notes and screenshots outside the
repository.
