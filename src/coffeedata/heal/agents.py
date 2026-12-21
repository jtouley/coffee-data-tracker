"""The models in the loop.

- fixer: a full agent harness (headless Claude Code by default, any command in config) in the sandbox worktree, with
  file, test and read-only SQL tools and no web tools.
- reviewer: a second agent, read-only, that answers with one JSON verdict.
- approver: one direct API call, deliberately given only the facts (the error, the diff, the outcome before and
  after) and never the fixer's explanation: agents are good at convincing other agents.
- tiebreak: one small call when the fast matcher can't tell whether two errors are the same incident.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .sandbox import Outcome, run
from .store import Incident

_JSON = re.compile(r"\{.*?\}", re.S)

FIXER_RULES = """\
Rules (they are enforced after you finish; a change that breaks one is thrown away):
- Fix the cause in the code. Never skip, xfail or delete a test, never lower an accuracy floor or raise a ceiling.
- Change as few files as you can, and only ones related to this failure. No refactors, no drive-by cleanups.
- Never edit: admin control-plane, auth or migrations; terraform; .github; crawler politeness (http.py,
  ratelimit.py, netguard.py, robots, the user agent); config/prod_health*.toml; contracts; eval/; pyproject.toml;
  uv.lock; CLAUDE.md; anything under src/coffeedata/heal/ or config/heal.toml.
- Never write to the Hugging Face Hub or any remote lake; never fetch a roaster's or importer's site.
- The lake at $COFFEEDATA_LAKE is your own copy. Query it read-only with `uv run coffeedata heal sql "<query>"`
  (paths relative to the lake, e.g. select count(*) from 'snapshots/*/*.parquet').
- Run the reproduction command until it passes, then the test module for each file you changed. Don't run the
  whole suite: the gates after you run the wider checks. Don't commit; stop when it passes.
"""


@dataclass
class Verdict:
    ok: bool
    reasons: list[str]
    raw: str = ""


def first_json(text: str) -> dict[str, Any] | None:
    """The last JSON object in a model's answer (a fenced block or a bare object)."""
    for m in reversed(list(_JSON.finditer(text))):
        try:
            value = json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _guides_text(guides: list[str]) -> str:
    if not guides:
        return "No earlier incident looks like this one."
    return "\n\n---\n\n".join(guides)


def fixer_prompt(incident: Incident, repro: Outcome, guides: list[str], lake: Path | None) -> str:
    files = ", ".join(incident.files[:12]) or "none named"
    return f"""You are repairing a failed data pipeline in an isolated sandbox (a git worktree of this repository).

## The incident {incident.id}
Source: {incident.source}
Error: {incident.message}
Seen {incident.count} time(s); files the failure names: {files}
Reproduce with: `{incident.repro}` (it fails now, exit {repro.exit_code}).

## The reproduction's output (tail)
```
{repro.tail(5000)}
```

## Guides from similar incidents
{_guides_text(guides)}

## Your sandbox
The worktree is your current directory. Lake copy: {lake or "none (this failure needs no lake)"}.

{FIXER_RULES}"""


def reviewer_prompt(incident: Incident, diff: str) -> str:
    return f"""You are reviewing an automated fix, read-only. Do not change any file.

The failure it claims to fix: {incident.message}
Reproduce with: `{incident.repro}`

The diff against the base:
```diff
{diff[:20000]}
```

Check: does it fix the cause (not hide the symptom: a special case for the test's input, a swallowed exception, a
weakened assertion)? Is it limited to this problem? Could it change other outputs or published data? Read the code
around it as you need.

Answer last with one JSON object, and nothing after it:
{{"verdict": "approve" or "reject", "reasons": ["...", "..."]}}"""


def run_fixer(cfg: dict[str, Any], prompt: str, cwd: Path, env: dict[str, str]) -> Outcome:
    a = cfg.get("agent", {})
    return run(list(a["fixer"]), cwd, env, int(a.get("timeout_s", 1800)), stdin=prompt)


def run_reviewer(cfg: dict[str, Any], prompt: str, cwd: Path, env: dict[str, str]) -> Verdict:
    a = cfg.get("agent", {})
    out = run(list(a["reviewer"]), cwd, env, int(a.get("timeout_s", 1800)), stdin=prompt)
    answer = first_json(out.output) if out.ok else None
    if answer is None:
        return Verdict(False, [f"the reviewer gave no verdict (exit {out.exit_code})"], out.tail(2000))
    reasons = [str(r) for r in answer.get("reasons", [])]
    return Verdict(str(answer.get("verdict", "")).lower() == "approve", reasons, out.tail(2000))


def _client() -> Any | None:
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return None
    import anthropic

    return anthropic.Anthropic()


def _ask(model: str | None, system: str, user: str, max_tokens: int = 300) -> dict[str, Any] | None:
    client = _client() if model else None
    if client is None:
        return None
    msg = client.messages.create(
        model=model, max_tokens=max_tokens, system=system, messages=[{"role": "user", "content": user}]
    )
    text = "".join(getattr(b, "text", "") for b in msg.content)
    return first_json(text)


APPROVER_SYSTEM = (
    "You are a go/no-go gate for an automated code change to a data pipeline. You see only facts: the error, the "
    "diff, and the outcome before and after. Say go only if the diff plainly fixes the error's cause, is small and "
    "on-topic, and could not plausibly corrupt or hide data. When in doubt, no-go. Answer with one JSON object: "
    '{"go": true or false, "reason": "<one sentence>"}'
)


def approve(cfg: dict[str, Any], error: str, diff: str, before: Outcome, after: Outcome) -> Verdict | None:
    """The approver's go or no-go, or None when it can't run (no model or no API key)."""
    user = (
        f"Error:\n{error}\n\nDiff:\n```diff\n{diff[:15000]}\n```\n\n"
        f"Before the change: exit {before.exit_code}\n```\n{before.tail(1500)}\n```\n\n"
        f"After the change: exit {after.exit_code}\n```\n{after.tail(1500)}\n```"
    )
    answer = _ask(cfg.get("approver", {}).get("model"), APPROVER_SYSTEM, user)
    if answer is None:
        return None
    return Verdict(answer.get("go") is True, [str(answer.get("reason", ""))])


def tiebreaker(cfg: dict[str, Any]) -> Any:
    """A tiebreak function for classify.assign, or None when no model or key is configured."""
    model = cfg.get("approver", {}).get("tiebreak_model")
    if not model or _client() is None:
        return None

    def same(a: str, b: str) -> bool | None:
        system = (
            "Two error messages from the same data pipeline. Are they the same failure (one incident, one fix)? "
            'Answer with one JSON object: {"same": true or false, "confidence": 0.0-1.0}'
        )
        answer = _ask(model, system, f"A: {a}\n\nB: {b}", 60)
        if answer is None or float(answer.get("confidence", 0)) < 0.6:
            return None
        return bool(answer.get("same"))

    return same
