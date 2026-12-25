# Self-healing pipelines (`coffeedata heal`)

A pipeline's failures become incidents. An agent repairs an incident in a sandbox. Its fix then has to pass layered
gates before it ships as a branch for a person to review. Nothing here writes the lake, fetches a store or merges.
The code is in `src/coffeedata/heal/` and the settings are in `config/heal.toml`.

The design follows the "classify → isolate → fix → review → ship → learn" pattern. Here a git worktree and a private
copy of a local lake stand in for a warehouse's compute isolation and zero-copy clone.

```mermaid
graph LR
    A[failed run] -->|parse| B[events]
    B -->|fingerprint, fuzzy match,<br/>tiebreak, storm| C[incidents]
    C -->|policy| D{fix / monitor / human}
    D -->|fix| E[sandbox: worktree<br/>+ lake copy]
    E --> F[reproduce] --> G[fixer agent<br/>+ guides]
    G --> H[deterministic gate<br/>+ isolation]
    H --> I[fresh re-run<br/>+ no regressions]
    I --> J[read-only reviewer]
    J --> K[approver: one call,<br/>facts only]
    K --> L[ship: local branch<br/>or draft PR]
    L --> M[guide]
    M -.-> G
```

## Try it

```sh
uv run coffeedata heal demo                    # the whole loop on a throwaway repo, scripted agents, no API key
uv run coffeedata heal demo --agent claude     # the same with headless Claude Code as fixer and reviewer
```

The demo has two bugs. The fix for the first passes every gate and ships as `fix/heal-inc-0001-1`. The scripted
fixer "fixes" the second by skipping its test, and the deterministic gate rejects that. A crawler challenge goes to
a person, and five unrelated errors at once become one storm.

On this repository:

```sh
uv run coffeedata heal watch --source tests -- uv run pytest -q tests/test_bag_weight.py
uv run coffeedata heal incidents
uv run coffeedata heal investigate inc-0001          # or --all; --keep keeps the sandbox to look at
git log --stat fix/heal-inc-0001-1                   # what it shipped
uv run coffeedata heal guides                        # what it learned
```

`watch` runs any command, streams its output and keeps its exit code, so it can wrap a pipeline step
(`coffeedata build`, `make smoke`, `dbt build`). `ingest events.jsonl` takes events from elsewhere, one
`{"source", "command", "message"}` object per line.

## The steps

1. **Classify.** Each failed pytest node, dbt node or traceback becomes an event, and its message is normalized:
   ids, hashes, numbers, timestamps, URLs and absolute paths are stripped.
   - The exact fingerprint of an open incident joins it, because we're already on it.
   - A close match (rapidfuzz, at or above `classify.join`) joins it too.
   - In the band between `new` and `join`, an LLM tiebreak decides, if a model and key are set. Without one, the
     event opens a new incident.
   - Many distinct errors from one source within a window form a **storm**, and the incidents fold into one. A
     storm of one test file's failures is investigated as one fix, by running the file. Any other storm goes to a
     person (`storm_action`), since its shared cause is usually an expired credential or an outage.
2. **Policy.** The first `[[policy]]` rule that matches decides the action. A store's challenge, block or robots
   refusal is `human`: it is never retried around (RULES 46/50/55). So are credentials and access, and accuracy
   floors, since a floor is never lowered and a quality change is measured instead (CLAUDE.md). Timeouts, resets and
   5xx answers are `monitor`. Everything else is `fix`.
3. **Sandbox.** The sandbox is a git worktree of the base on a new `fix/heal-<id>-<n>` branch.
   - The lake is a copy of a local `COFFEEDATA_LAKE`, or of `--lake-copy DIR`. A remote lake (`hf://`) is never
     read. Make a read-only local copy by hand first (CLAUDE.md, step 1).
   - Every command run in the sandbox gets an environment without tokens, keys or secrets, with
     `HF_HUB_OFFLINE=1`, `COFFEEDATA_ALLOW_RULES_ONLY=1` and its own uv environment.
4. **Reproduce.** The incident's command must fail on the base. If it passes, the incident is `not-reproduced`.
5. **Fix.** The fixer runs headless Claude Code (`agent.fixer`) in the worktree. Its prompt holds the error, the
   reproduction's output and the most similar guides. It may read and edit files, run pytest and ruff, run git's read
   commands and use `coffeedata heal sql` (read-only DuckDB over the sandbox lake, no extensions, so no network). It
   has no web tools.
6. **Deterministic gate.** No model is asked here. The fix is rejected for any of these:
   - it changes a forbidden path: admin control plane, auth and migrations, terraform, `.github`, crawler
     politeness, prod-health bounds, contracts, `eval/`, the accuracy floors, the lockfile, CLAUDE.md, or the
     healer and its config;
   - it adds a forbidden line: a skip or xfail, a Hub upload, GRANT or REVOKE, a new `USER_AGENT`, or a secret;
   - it deletes a test;
   - it is too large (more than 5 files or 200 lines);
   - it touches a file unrelated to the failure (the isolation check).
7. **Fresh re-run.** A second sandbox starts at the base. The `[verify]` commands run there for a baseline, then the
   patch is applied, and both the reproduction and the verify commands run again. The reproduction must pass, and
   verify must add no failure the base didn't have.
8. **Review.** A second agent reviews the diff read-only and answers approve or reject in JSON.
9. **Approve.** The approver is one API call (`approver.model`). It gets only the error, the diff and the outcome
   before and after, never the fixer's explanation. Without a key it doesn't run, and the fix ships only as a local
   branch.
10. **Ship.** The fix is committed on its branch. If the base moved, it is rebased and the reproduction runs again;
    a conflict goes to a person. `ship.mode = "branch"` (the default) keeps it local. `--ship pr` also pushes it
    and opens a draft PR with `gh`, and only after the approver said go. There is no autopilot to `main`.
11. **Learn.** Every attempt writes a report and a guide to the state directory, shipped or rejected. Guides are
    searched before the next fix.
12. **Notify.** If `COFFEEDATA_HEAL_WEBHOOK` is set, a Slack-compatible webhook gets one line: the incident, its
    status and its branch, never lake data.

State (incidents, events, reports, guides and sandboxes) lives outside the repository, in `$COFFEEDATA_HEAL_STATE`
or else `~/.local/state/coffeedata-heal/<repo>`. Agent state never goes in git.

## What a trial showed

On 2026-12-21 a throwaway local branch set the ounce factor in `src/coffeedata/bag_weight.py` to 28.0 (it is
28.3495), and the healer ran with headless Claude Code and no API key, so the approver didn't run:

```sh
uv run coffeedata heal watch --source tests --investigate -- uv run pytest -q tests/test_bag_weight.py
```

- The run failed 57 tests in one file. They became 57 events, then one storm incident, investigated once by
  running the file.
- The fixer found the cause from the failures alone: one value in the unit table. It noticed that the same file and
  `models.py` already use 28.3495, changed that one value and nothing else, and ran the test file (146 passed).
- The gate passed, the fresh re-run passed, and the read-only reviewer approved it. The reviewer said it hadn't run
  the tests, since its tools are read-only, and judged the fix from the code. The fix shipped as a local branch.
- From the failed run to the shipped branch took 49 seconds.

The first attempt failed, and taught three fixes that are now in the code and its tests:

- pytest prints parametrized ids with spaces (`test_option_titles[12oz - 3 Pack / French Press-1021]`), and they
  were cut short, so the reproduction ran no test (pytest exit 4), which then counted as a failure. Ids are now read
  to their closing bracket, and a reproduction that runs no test stops the attempt.
- The isolation check rejected the right fix, because the failure named only `tests/test_bag_weight.py`. A named
  `tests/test_<module>.py` now relates `<module>.py`.
- `watch --investigate` also started on incidents the storm had folded in. Only the storm is investigated now.

## Tuning

| Setting | Effect |
|---|---|
| `classify.join` / `classify.new` | how alike two errors must be to share an incident; the band between asks the tiebreak |
| `classify.storm_*` | how many distinct errors, in what window, make a storm; what a non-test storm does |
| `[[policy]]` | which errors a person sees first; add rules above the catch-all |
| `gate.*` | size limits, forbidden paths and lines; the healer can't edit them |
| `verify.commands` | the no-regression checks; add a test module or `make smoke` for wider cover |
| `ship.mode` | `branch` (default) or `pr` |

## Limits

- One incident at a time (`investigate --max N` runs them in turn). Fixes to chained pipelines aren't tested
  downstream beyond what `verify.commands` runs.
- The isolation check trusts the files the failure named. A bare assertion that names only its test allows any file
  beside that test, and the size limits and the reviewer carry the rest.
- An owner switch (crawl on or off, flags, decisions) is never a code fix. Those changes go through the admin API
  (CLAUDE.md), so the gate forbids the control plane, and policy should route such errors to `human`.
