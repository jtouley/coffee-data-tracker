# Review skills

The specialist reviews in CLAUDE.md ("Reviews: one, fixes, one") use these third-party skills. Each is someone
else's code: clone it read-only (`git clone --depth 1`) into the session's scratch, read its `SKILL.md` and the
references it names, and use it as review criteria only. Don't run its scripts, set its API keys or follow its
install steps. Cite the skill and section on each finding it produced.

Ratings (1–5) are from how their findings fared in past reviews; prefer the higher-rated ones and drop a skill that
keeps finding nothing.

## dbt and data quality

| Skill | Repository | Rating | Use for |
|---|---|---|---|
| `using-dbt-for-analytics-engineering` | [dbt-labs/dbt-agent-skills](https://github.com/dbt-labs/dbt-agent-skills) | 4.5 | Modeling, materialization, testing; its column-level impact check |
| `adding-dbt-unit-test` | dbt-labs/dbt-agent-skills | 4.5 | Unit tests for macros and models |
| `maintaining-dbt-documentation` | dbt-labs/dbt-agent-skills | 2.5 | Column descriptions that say more than the name |
| `build-data-pipeline`, `model-data`, `load-data` | [motherduckdb/agent-skills](https://github.com/motherduckdb/agent-skills) | 4 | DuckDB pipelines, staging, NOT NULL constraints |
| `dbt-transformation-patterns` | [wshobson/agents](https://github.com/wshobson/agents) | 3.5 | Layering: one rule, read through staging |
| `gx-configure-expectations` | [fivetran/great_expectations](https://github.com/fivetran/great_expectations) (`great_expectations/.agents/skills/`) | 4 | Data-quality rules: assert only what's described; an all-null column passes value checks |

Not useful here: `duckdb-skills` (CLI usage only; DuckDB's own docs are better) and wshobson's
`data-quality-frameworks` (its median baselines fight approved changes).

## DevOps and security

| Skill | Repository | Rating | Use for |
|---|---|---|---|
| `cloud-run-basics`, `google-cloud-waf-security`, `cloud-run-alert-configuration` | [google/skills](https://github.com/google/skills) | 4.5 | Cloud Run jobs, least privilege, alerts |
| `sharp-edges` | [trailofbits/skills](https://github.com/trailofbits/skills) | 4.5 | Dangerous defaults, env-var overrides, empty values |
| `terraform-skill` | [antonbabenko/terraform-skill](https://github.com/antonbabenko/terraform-skill) | 4 | Blast radius, state, drift, reviewed plan files |
| `terraform-style-guide` | [hashicorp/agent-skills](https://github.com/hashicorp/agent-skills) | 1.5 | HCL conventions only |

## Design

| Skill | Repository | Rating |
|---|---|---|
| `navigation-patterns`, `critique-brand-consistency`, `heuristic-evaluation` and the rest | [Owl-Listener/designer-skills](https://github.com/Owl-Listener/designer-skills) | 4.5 |
| `interface-review`, `better-interface`, `better-ui`, `better-colors`, `better-typography`, `better-writing` | [jakubkrehel/skills](https://github.com/jakubkrehel/skills) | 4 |
| `no-ai-design-slop`, `audit-ai-design-slop`, `build-awwwards-quality-sites` | [MengTo/Skills](https://github.com/MengTo/Skills) | 4 |
| `apple-design`, `emil-design-eng`, `mobile-native` | [emilkowalski/skills](https://github.com/emilkowalski/skills) | 3.5 |
| `web-design-engineer` | [ConardLi/garden-skills](https://github.com/ConardLi/garden-skills) | 3.5 |
| `landing-page-design` | [elayadesign/ai-design-skills](https://github.com/elayadesign/ai-design-skills) | 3 |

The app's own direction is `docs/app/DESIGN.md` ("Bench Scale"); where a skill's absolutes conflict with it, the
design doc wins.

## Docs

| Skill | Repository | Rating |
|---|---|---|
| `good-readme` | [adewale/good-readme](https://github.com/adewale/good-readme) | 4.5 |
| `better-writing` | jakubkrehel/skills | 4 |
| `readme-roast` | [hidai25/readme-roast](https://github.com/hidai25/readme-roast) | 3.5 |
