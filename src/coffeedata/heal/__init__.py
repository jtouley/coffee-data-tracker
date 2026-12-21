"""Self-healing pipelines: failures become incidents, and an agent repairs them in a sandbox, behind gates
(docs/HEAL.md).

    events    a failed command's output -> error events (pytest, dbt, a traceback, anything else)
    classify  an event -> an incident: an exact fingerprint, a close match, an LLM tiebreak, or an error storm;
              then the policy: fix, monitor or human
    sandbox   a git worktree of the base and a private copy of a local lake; secrets scrubbed from the env
    agents    the fixer and the read-only reviewer (headless Claude Code), the approver and the tiebreaker (one API
              call each)
    gate      the deterministic gate and the isolation check over the diff
    guides    what earlier incidents taught: searched before a fix, written after one
    loop      investigate -> reproduce -> fix -> gate -> re-run fresh -> review -> approve -> ship -> learn
    cli       `coffeedata heal ...`

Nothing here writes the lake, fetches a store, or merges: a fix ships as a local branch (or a draft PR) for a person.
"""
