# For every coding agent

Before you start, read [CLAUDE.md](CLAUDE.md): it holds this repo's own rules, whichever agent you are.

Then read the shared working agreement, `rules/AGENTS.md` in the private repo jtouley/playbook, and use its `skills/` for
reviews and fixes. It isn't on the web: use
`gh api repos/jtouley/playbook/contents/<path> -H 'Accept: application/vnd.github.raw'`, or attach the repo. If you can't
read it, say so and follow this repo's own rules, which win wherever they are stricter or state an exception.

## Public websites

For every public-facing website in this repository, including registry.coffee,
the catalog, legal pages and app.registry.coffee, use the upstream
[ui-research](https://aiforui.dev/skills/ui-research) skill (by Emil Kowalski,
MIT) before changing UI or flows. Do not vendor the skill files into this
repository. Finish the read-only research and share the recommendation
separately from implementation. Keep research notes and screenshots outside the
repository.
