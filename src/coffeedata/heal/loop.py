"""The healer's loop for one incident:

    reproduce -> guides -> fix -> deterministic gate + isolation -> re-run on a fresh sandbox (+ verify) ->
    read-only review -> approver -> ship (a local branch, or a draft PR) -> learn (a guide) -> notify

Any step that fails stops the attempt; the attempt's report (every step's result) is kept in the state directory and
summarised in a guide. A fix never reaches the base branch from here: a person merges it.
"""

from __future__ import annotations

import json
import os
import shlex
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import agents, gate, guides, sandbox
from .classify import Tiebreak, assign
from .events import Event, now, parse_output
from .sandbox import Outcome, Sandbox, SandboxError, git
from .store import Incident, Store


@dataclass
class Ctx:
    repo: Path
    store: Store
    cfg: dict[str, Any]
    base: str
    lake_src: str | None = None
    lake_copy: Path | None = None
    ship: str = "branch"  # branch, pr or none
    keep: bool = False
    webhook: str | None = None
    log: Callable[[str], None] = print


@dataclass
class Attempt:
    incident: Incident
    report: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.report = {"incident": self.incident.id, "started": now(), "steps": {}, "files": []}

    def step(self, name: str, result: str, **extra: Any) -> None:
        self.report["steps"][name] = {"result": result, **extra}


class Stop(Exception):
    def __init__(self, status: str, why: str) -> None:
        super().__init__(why)
        self.status = status


def record(
    store: Store, cfg: dict[str, Any], events: list[Event], tiebreak: Tiebreak | None
) -> list[tuple[Incident, str]]:
    """Classify events into incidents and save them."""
    out = []
    for e in events:
        inc, how = assign(store, cfg, e, tiebreak)
        store.log_event(e, inc.id, how)
        out.append((inc, how))
    store.save()
    return out


def _new_sandbox(ctx: Ctx, name: str, branch: str | None, base: str) -> Sandbox:
    max_mb = float(ctx.cfg.get("sandbox", {}).get("max_lake_mb", 2048))
    return sandbox.create(
        ctx.repo, ctx.store.sandboxes, name, base, branch, ctx.lake_src, ctx.lake_copy, max_mb
    )


def _reproduce(ctx: Ctx, a: Attempt, sb: Sandbox) -> Outcome:
    out = sb.run(a.incident.repro)
    a.step("reproduce", f"exit {out.exit_code}", tail=out.tail(3000))
    if "pytest" in a.incident.repro and out.exit_code in (4, 5):
        raise Stop(
            "failed", f"the reproduction command is broken: pytest exit {out.exit_code} (no such test)"
        )
    if out.ok:
        raise Stop("not-reproduced", "the reproduction passes on the base: nothing to fix (flaky or fixed)")
    return out


def _fix(ctx: Ctx, a: Attempt, sb: Sandbox, repro: Outcome) -> str:
    found = guides.search(ctx.store.guides, a.incident.normalized)
    a.step("guides", f"{len(found)} similar")
    prompt = agents.fixer_prompt(a.incident, repro, found, sb.lake)
    out = agents.run_fixer(ctx.cfg, prompt, sb.worktree, sb.env(agent=True))
    a.step("fixer", f"exit {out.exit_code}", tail=out.tail(3000))
    if not out.ok:
        raise Stop("failed", f"the fixer exited {out.exit_code}")
    git(sb.worktree, "add", "-A")
    diff = git(sb.worktree, "diff", "--cached", "--no-color", sb.base_sha)
    a.report["files"] = gate.changed_paths(diff)
    a.report["diffstat"] = git(sb.worktree, "diff", "--cached", "--stat", sb.base_sha)
    return diff


def _gate(ctx: Ctx, a: Attempt, diff: str) -> None:
    findings = [str(f) for f in gate.check(diff, ctx.cfg, a.incident.files)]
    a.step("gate", "pass" if not findings else f"{len(findings)} finding(s)", findings=findings)
    if findings:
        raise Stop("rejected", "the deterministic gate: " + "; ".join(findings))


def _verify_commands(ctx: Ctx, files: list[str]) -> list[str]:
    py = [f for f in files if f.endswith(".py")]
    cmds = ctx.cfg.get("verify", {}).get("commands", [])
    return [c.replace("{py_files}", shlex.join(py)) for c in cmds if py or "{py_files}" not in c]


def _failures(cmd: str, out: Outcome) -> set[str]:
    """The fingerprints of a verify command's failures (empty when it passed)."""
    return (
        set() if out.ok else {e.fingerprint for e in parse_output("verify", cmd, out.exit_code, out.output)}
    )


def _regressions(fresh: Sandbox, cmds: list[str], baseline: dict[str, set[str]]) -> list[str]:
    """Verify commands that fail with a failure the base didn't have: a fix may leave other incidents' failures
    alone, but it adds none."""
    out = []
    for cmd in cmds:
        after = fresh.run(cmd)
        if new := _failures(cmd, after) - baseline[cmd]:
            out.append(f"{cmd}: {len(new)} new failure(s): {after.tail(400)}")
    return out


def _rerun_fresh(ctx: Ctx, a: Attempt, sb: Sandbox, diff: str) -> Outcome:
    """A new sandbox at the base (no state left over from debugging): the verify commands' baseline, then the patch,
    the reproduction and the verify commands again."""
    fresh = _new_sandbox(ctx, f"{sb.root.name}-verify", None, sb.base_sha)
    cmds = _verify_commands(ctx, a.report["files"])
    try:
        baseline = {c: _failures(c, fresh.run(c)) for c in cmds}
        patch = fresh.root / "fix.patch"
        patch.write_text(diff + "\n")
        git(fresh.worktree, "apply", "--whitespace=nowarn", str(patch))
        after = fresh.run(a.incident.repro)
        failed = _regressions(fresh, cmds, baseline) if after.ok else []
    finally:
        fresh.remove()
    a.step("rerun", f"exit {after.exit_code}", tail=after.tail(2000), verify_failed=failed)
    if not after.ok:
        raise Stop("rejected", "the reproduction still fails on a fresh sandbox with the fix")
    if failed:
        raise Stop("rejected", "verify: " + failed[0][:300])
    return after


def _review(ctx: Ctx, a: Attempt, sb: Sandbox, diff: str) -> None:
    v = agents.run_reviewer(
        ctx.cfg, agents.reviewer_prompt(a.incident, diff), sb.worktree, sb.env(agent=True)
    )
    a.step("review", "approve" if v.ok else "reject", reasons=v.reasons)
    if not v.ok:
        raise Stop("rejected", "the reviewer: " + "; ".join(v.reasons)[:300])


def _approve(ctx: Ctx, a: Attempt, diff: str, before: Outcome, after: Outcome) -> bool:
    """True with a go, False when the approver couldn't run; a no-go stops."""
    v = agents.approve(ctx.cfg, a.incident.message, diff, before, after)
    if v is None:
        a.step("approver", "not run (no approver model or API key): ship as a branch only")
        return False
    a.step("approver", "go" if v.ok else "no-go", reasons=v.reasons)
    if not v.ok:
        raise Stop("rejected", "the approver: " + "; ".join(v.reasons))
    return True


def _git_env(sb: Sandbox) -> dict[str, str]:
    """os.environ, with a fallback identity for the commit and the rebase when git has none configured."""
    env = dict(os.environ)
    if not git(sb.worktree, "config", "user.email", check=False):
        for who in ("AUTHOR", "COMMITTER"):
            env.setdefault(f"GIT_{who}_NAME", "coffeedata heal")
            env.setdefault(f"GIT_{who}_EMAIL", "heal@localhost")
    return env


def _commit(sb: Sandbox, a: Attempt) -> None:
    inc = a.incident
    title = inc.why.rsplit(": ", 1)[-1] if inc.storm else inc.message
    msg = f"Heal: {title[:60]}\n\nIncident {inc.id} ({inc.source}), reproduced with\n`{inc.repro}`.\n"
    out = sandbox.run(["git", "commit", "-q", "-m", msg], sb.worktree, _git_env(sb), 120)
    if not out.ok:
        raise SandboxError(f"git commit: {out.tail(300)}")


def _rebase_if_moved(ctx: Ctx, a: Attempt, sb: Sandbox) -> None:
    """The base moved while we worked: replay the fix on it, and prove it again there."""
    head = git(ctx.repo, "rev-parse", ctx.base)
    if head == sb.base_sha:
        a.step("base", "unchanged")
        return
    rebased = sandbox.run(["git", "rebase", "-q", head], sb.worktree, _git_env(sb), 120)
    if not rebased.ok:
        git(sb.worktree, "rebase", "--abort", check=False)
        raise Stop("needs-human", f"{ctx.base} moved and the fix no longer applies")
    out = sb.run(a.incident.repro)
    a.step("base", f"moved to {head[:9]}; rebased; reproduction exit {out.exit_code}")
    if not out.ok:
        raise Stop("needs-human", f"{ctx.base} moved and the fix no longer passes on it")


def _open_pr(ctx: Ctx, a: Attempt, sb: Sandbox) -> str:
    assert sb.branch
    git(ctx.repo, "push", "-q", "-u", "origin", sb.branch)
    body = f"Automated fix for incident {a.incident.id}.\n\n```\n{a.report.get('diffstat', '')}\n```\n"
    out = sandbox.run(
        ["gh", "pr", "create", "--draft", "--head", sb.branch, "--base", ctx.base,
         "--title", f"Heal: {a.incident.message[:55]}", "--body", body],
        ctx.repo, dict(os.environ), 120,
    )  # fmt: skip
    return out.output.strip() if out.ok else f"push ok; gh pr create failed: {out.tail(300)}"


def _ship(ctx: Ctx, a: Attempt, sb: Sandbox, approved: bool) -> str:
    _commit(sb, a)
    _rebase_if_moved(ctx, a, sb)
    a.incident.branch = sb.branch
    where = _open_pr(ctx, a, sb) if ctx.ship == "pr" and approved else f"local branch {sb.branch}"
    a.step("ship", where)
    return "shipped"


def _attempt(ctx: Ctx, a: Attempt, sb: Sandbox) -> str:
    before = _reproduce(ctx, a, sb)
    diff = _fix(ctx, a, sb, before)
    _gate(ctx, a, diff)
    after = _rerun_fresh(ctx, a, sb, diff)
    _review(ctx, a, sb, diff)
    approved = _approve(ctx, a, diff, before, after)
    if ctx.ship == "none":
        a.step("ship", "not shipped (--ship none)")
        return "fixed"
    return _ship(ctx, a, sb, approved)


def notify(ctx: Ctx, inc: Incident, status: str, why: str) -> None:
    """A one-line webhook post (Slack-compatible): the incident, its status and its branch; never lake data."""
    if not ctx.webhook:
        return
    text = (
        f"heal {inc.id} ({inc.source}): {status}"
        + (f" on {inc.branch}" if inc.branch else "")
        + f". {why}"[:300]
    )
    req = urllib.request.Request(
        ctx.webhook, json.dumps({"text": text}).encode(), {"Content-Type": "application/json"}
    )
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except OSError as e:
        ctx.log(f"  notify failed: {type(e).__name__}")


def _finish(ctx: Ctx, a: Attempt, sb: Sandbox | None, status: str, why: str) -> str:
    inc = a.incident
    a.report |= {"status": status, "why": why, "finished": now()}
    if sb is not None and not ctx.keep:
        sb.remove()
        if status not in ("shipped", "fixed") and sb.branch:
            git(ctx.repo, "branch", "-q", "-D", sb.branch, check=False)
    inc.status = status
    report = ctx.store.write_report(inc, a.report)
    guides.write(ctx.store.guides, inc, a.report)
    ctx.store.save()
    ctx.log(f"{inc.id}: {status}. {why}\n  report: {report}")
    notify(ctx, inc, status, why)
    return status


def investigate(ctx: Ctx, inc: Incident, force: bool = False) -> str:
    """Run one attempt at the incident; its new status."""
    if inc.action != "fix" and not force:
        ctx.log(f"{inc.id}: policy says {inc.action} ({inc.why}); not investigating (use --force)")
        return inc.status
    a = Attempt(inc)
    inc.status = "investigating"
    branch = f"fix/heal-{inc.id}-{len(inc.attempts) + 1}" if ctx.ship != "none" else None
    sb: Sandbox | None = None
    try:
        sb = _new_sandbox(ctx, f"{inc.id}-{len(inc.attempts) + 1}", branch, ctx.base)
        a.report["base"] = sb.base_sha
        ctx.log(f"{inc.id}: sandbox {sb.root} at {sb.base_sha[:9]}, lake {sb.lake or 'none'}")
        status, why = _attempt(ctx, a, sb), "the fix passed every gate"
    except Stop as s:
        status, why = s.status, str(s)
    except SandboxError as e:
        status, why = "failed", str(e)
    return _finish(ctx, a, sb, status, why)
